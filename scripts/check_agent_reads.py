"""Inbox reads and annotations on TEMP data, including private mailbox isolation."""
from contextlib import contextmanager,ExitStack
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.lead_management import database,identity,agent_reads

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','audit_log','agent','agent_run','approval_policy','forecast_snapshot','edify_chat_session','edify_chat_message')
            for table in tables:
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                has_tenant=connection.scalar(text("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=:table AND column_name='tenant_id')"),dict(table=table))
                if has_tenant:
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_lead')
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0];app.dependency_overrides[identity.resolve_identity]=lambda:current
            other=users[0].model_copy(update=dict(user_id=str(uuid4()),email='other@example.test'))
            actor_ids={}
            for user in users+[other]:
                with fixture_session(user.tenant_id) as session:
                    actor=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Fixture operator') RETURNING id"),dict(tenant=user.tenant_id))
                    actor_ids[user.user_id]=actor
                    session.execute(text("INSERT INTO app_user(id,tenant_id,party_id,email,name,role) VALUES (:id,:tenant,:party,:email,'Fixture','admin')"),dict(id=user.user_id,tenant=user.tenant_id,party=actor,email=user.email))
            with fixture_session(current.tenant_id) as session:
                party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,phone,email) VALUES (:tenant,'person','Fixture contact','+919876543210','contact@example.test') RETURNING id"),dict(tenant=current.tenant_id))
                private_party=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Private-only contact') RETURNING id"),dict(tenant=current.tenant_id))
                work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,'LEAD-INBOX','lead',:party) RETURNING id"),dict(tenant=current.tenant_id,party=party))
                session.execute(text("INSERT INTO lead(tenant_id,work_item_id,rating,advisor_id) VALUES (:tenant,:work,'hot',:actor)"),dict(tenant=current.tenant_id,work=work,actor=actor_ids[current.user_id]))
                account_ids=[]
                for user in (current,other):
                    account_ids.append(session.scalar(text("INSERT INTO gmail_account(tenant_id,app_user_id,email,refresh_token,is_shared) VALUES (:tenant,:user,:email,'fixture-refresh',false) RETURNING id"),dict(tenant=current.tenant_id,user=user.user_id,email=user.email)))
                conversations=[]
                for channel,contact in [('sms',party),('email',party),('email',private_party)]:
                    conversations.append(session.scalar(text("INSERT INTO tw_conversation(tenant_id,party_id,channel,last_message_text,last_message_at,unread_count) VALUES (:tenant,:party,:channel,'private-hidden-preview',now(),2) RETURNING id"),dict(tenant=current.tenant_id,party=contact,channel=channel)))
                sms,email,private=conversations
                for conv,channel,body,mailbox,minute in [(sms,'sms','Visible SMS',None,2),(email,'email','Visible personal email',account_ids[0],2),(email,'email','private-hidden-preview',account_ids[1],1),(private,'email','Private-only message',account_ids[1],1)]:
                    session.execute(text("INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,status,gmail_account_id,sent_at) VALUES (:tenant,:conv,'inbound',:channel,'message',:body,'received',:account,now()-interval '1 minute'*:minute)"),dict(tenant=current.tenant_id,conv=conv,channel=channel,body=body,account=mailbox,minute=minute))
                session.execute(text("UPDATE tw_conversation SET last_message_text='Visible SMS' WHERE id=:id"),dict(id=sms))
            with patch.object(agent_reads,'tenant_session',fixture_session):
                client=TestClient(app);url='/api/lead-management/agents'
                sessions={}
                for user in users+[other]:
                    with fixture_session(user.tenant_id) as session:
                        chat=session.scalar(text("INSERT INTO edify_chat_session(tenant_id,user_id,title) VALUES (:tenant,:actor,'Private chat') RETURNING id"),dict(tenant=user.tenant_id,actor=actor_ids[user.user_id]))
                        session.execute(text("INSERT INTO edify_chat_message(tenant_id,user_id,session_id,question,answer) VALUES (:tenant,:actor,:chat,'Private question','Private answer')"),dict(tenant=user.tenant_id,actor=actor_ids[user.user_id],chat=chat))
                        sessions[user.user_id]=chat
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("INSERT INTO agent(tenant_id,key,name,domain,operates_on,enabled) VALUES (:tenant,'scoring','Lead Scoring','sales','lead',true)"),dict(tenant=current.tenant_id))
                    run=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,state) VALUES (:tenant,'RUN-FIXTURE','agent_run','completed') RETURNING id"),dict(tenant=current.tenant_id))
                    session.execute(text("INSERT INTO agent_run(tenant_id,work_item_id,agent_key,run_id,status,target,live,steps) VALUES (:tenant,:run,'scoring','RUN-FIXTURE','completed','Fixture lead',false,'[]')"),dict(tenant=current.tenant_id,run=run))
                catalog=client.get(url+'/catalog');assert catalog.status_code==200,catalog.text
                assert catalog.json()['agents'][0]['runsToday']==1
                assert client.get(url+'/runs').json()['runs'][0]['glyph']=='blue'
                assert client.get(url+'/recent').json()['recent'][0]['status']=='done'
                assert len(client.get(url+'/scoring/runs').json()['runs'])==1
                assert client.patch(url+'/unknown',json={'mode':'auto'}).status_code==404
                assert client.patch(url+'/scoring',json={'enabled':False,'mode':'manual'}).status_code==200
                assert client.get(url+'/runs').json()=={'runs':[]}
                own='/edify/sessions/'+str(sessions[current.user_id]);hidden='/edify/sessions/'+str(sessions[other.user_id])
                assert len(client.get(url+'/edify/sessions').json()['sessions'])==1
                assert client.get(url+own).json()['messages'][0]['answer']=='Private answer'
                assert client.get(url+hidden).status_code==404
                assert client.patch(url+hidden,json={'title':'Forbidden'}).status_code==404
                assert client.delete(url+hidden).status_code==404
                assert client.patch(url+own,json={'title':'Renamed'}).status_code==200
                assert client.get(url+own).json()['session']['title']=='Renamed'
                assert client.delete(url+own).status_code==200
                assert client.get(url+own).status_code==404
                current=users[1]
                assert client.get(url+'/catalog').json()['agents']==[]
                assert client.get(url+'/scoring/runs').json()['runs']==[]
                print('Agent read/settings: catalog, cards, run history, admin updates, session ownership/rename/delete and tenant isolation passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All agent dashboard fixtures rolled back; no model calls made.')
