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
from app.lead_management import database,identity,agent_reads,agent_actions,agent_context,agent_runtime,agent_provider,agent_forecast,agent_edify

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','program_course','support_case','audit_log','agent','agent_run','approval_policy','forecast_snapshot','edify_chat_session','edify_chat_message','approval')
            for table in tables:
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                has_tenant=connection.scalar(text("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=:table AND column_name='tenant_id')"),dict(table=table))
                if has_tenant:
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                    connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_lead')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_run')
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
            with ExitStack() as stack:
                for module in (agent_actions,agent_context,agent_runtime,agent_forecast,agent_edify):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                stack.enter_context(patch.object(agent_provider,'configured'))
                model=stack.enter_context(patch.object(agent_provider,'structured'))
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("INSERT INTO party(tenant_id,kind,name,is_system) VALUES (:tenant,'org','System',true)"),dict(tenant=current.tenant_id))
                    for key in ('scoring','nba','outreach','forecast'):
                        session.execute(text("INSERT INTO agent(tenant_id,key,name,domain,operates_on,enabled) VALUES (:tenant,:key,:key,'sales','lead',true)"),dict(tenant=current.tenant_id,key=key))
                model.return_value=agent_provider.Result(agent_actions.Score(score=80,scoreLabel='Hot lead',scoreDesc='Confirm the next demo',signals=[dict(text='Demo requested',weight='+10',kind='pos')]),'fixture-model')
                client=TestClient(app);base='/api/lead-management/agents'
                result=client.post(base+'/scoring/score/LEAD-INBOX');assert result.status_code==200,result.text
                assert result.json()['after']['score']==80 and result.json()['before']['rating']=='hot'
                sent_context=model.call_args.args[1]
                assert 'Visible personal email' in sent_context and 'private-hidden-preview' not in sent_context
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT score FROM lead WHERE work_item_id=:work'),dict(work=work))==80
                    assert session.scalar(text('SELECT rating FROM lead WHERE work_item_id=:work'),dict(work=work))=='hot'
                    assert session.scalar(text("SELECT count(*) FROM agent_run WHERE status='completed'"))==1
                model.return_value=agent_provider.Result(agent_actions.Nba(nbaLabel='Confirm demo',nbaIcon='clock',nbaHeadline='Call to confirm demo',nbaWhy='The lead requested a demo',nbaConfidence=75),'fixture-model')
                assert client.post(base+'/nba/suggest/LEAD-INBOX').status_code==200
                model.return_value=agent_provider.Result(agent_actions.Draft(subject='Your demo',body='Can we confirm your demo?'),'fixture-model')
                drafted=client.post(base+'/outreach/draft/LEAD-INBOX');assert drafted.status_code==201,drafted.text
                with fixture_session(current.tenant_id) as session:
                    row=session.execute(text('SELECT status,mode,proposed FROM approval WHERE id=:id'),dict(id=drafted.json()['approvalId'])).mappings().one()
                    assert row['status']=='pending' and row['mode']=='supervised' and row['proposed']['channel']=='email'
                    assert session.scalar(text("SELECT count(*) FROM tw_message WHERE direction='outbound'"))==0
                model.return_value=agent_provider.Result(agent_forecast.Narrative(headline='Pipeline',healthSummary='One active lead',risks=[],opportunities=[],priorityLeads=[dict(leadNumber='LEAD-INBOX',reason='Requested a demo')],monthTargetReadout='No target configured'),'fixture-model')
                forecast=client.post(base+'/forecast/run');assert forecast.status_code==200,forecast.text
                assert forecast.json()['numbers']['totals']['activeLeads']==1
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM forecast_snapshot'))==1
                model.return_value=agent_provider.Result(agent_forecast.Narrative(headline='Pipeline',healthSummary='Invented lead',risks=[],opportunities=[],priorityLeads=[dict(leadNumber='LEAD-OTHER-TENANT',reason='Invented')],monthTargetReadout='No target'),'fixture-model')
                assert client.post(base+'/forecast/run').status_code==502
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM forecast_snapshot'))==1
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"),dict(tenant=current.tenant_id,party=party))
                model.return_value=agent_provider.Result(agent_edify.Answer(answer='One active lead',citations=[dict(kind='lead',ref='LEAD-INBOX',label='Fixture contact'),dict(kind='lead',ref='LEAD-INVENTED',label='Invented')],suggestedAction=dict(action='draft_outreach',leadNumber='LEAD-INVENTED',label='Draft',rationale='Invented')),'fixture-model')
                asked=client.post(base+'/edify/ask',json=dict(question='How many active leads?'));assert asked.status_code==200,asked.text
                assert len(asked.json()['citations'])==1 and asked.json()['suggestedAction'] is None
                context=model.call_args.args[1]
                assert '"activeLeads": 1' in context and 'private-hidden-preview' not in context
                sid=asked.json()['sessionId']
                assert client.post(base+'/edify/ask',json=dict(question='What next?',sessionId=sid)).status_code==200
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM edify_chat_message WHERE session_id=:id'),dict(id=sid))==2
                    assert session.scalar(text('SELECT count(*) FROM edify_chat_session'))==1
                    assert session.scalar(text("SELECT count(*) FROM tw_message WHERE direction='outbound'"))==0
                before=model.call_count;current=other
                assert client.post(base+'/edify/ask',json=dict(question='Private session?',sessionId=sid)).status_code==404
                current=users[1]
                assert client.post(base+'/edify/ask',json=dict(question='Other tenant?',sessionId=sid)).status_code==404
                assert model.call_count==before
                current=users[0]
                from fastapi import HTTPException
                model.side_effect=HTTPException(502,'Fixture provider failure')
                failed=client.post(base+'/scoring/score/LEAD-INBOX');assert failed.status_code==502,failed.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM agent_run WHERE status='failed' AND live=false"))==2
                    assert session.scalar(text('SELECT score FROM lead WHERE work_item_id=:work'),dict(work=work))==80
                    session.execute(text("UPDATE agent SET enabled=false WHERE key='scoring'"))
                before=model.call_count
                assert client.post(base+'/scoring/score/LEAD-INBOX').status_code==409
                current=users[1]
                assert client.post(base+'/scoring/score/LEAD-INBOX').status_code==404
                assert model.call_count==before
                print('Agent actions: score/signals with human rating preserved, private evidence filtering, NBA, supervised draft only, persisted success/failure and tenant/disabled gates passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All agent-action fixtures rolled back; model and external delivery calls were not made.')
