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
from app.lead_management import database,identity,inbox_reads,inbox_actions,inbox_promote,inbox_ai

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','audit_log')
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
            with ExitStack() as stack:
                for module in (inbox_reads,inbox_actions,inbox_promote,inbox_ai):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                stack.enter_context(patch.object(inbox_reads,'media_url',return_value=None))
                client=TestClient(app,raise_server_exceptions=False);url='/api/lead-management/twilio';base=url+'/conversations'
                result=client.get(base);assert result.status_code==200,result.text
                assert len(result.json()['conversations'])==2
                assert 'private-hidden-preview' not in result.text
                assert client.get(base+'?q=private-hidden-preview').json()['conversations']==[]
                assert client.get(base+'/counts').json()['all']==2
                assert client.get(base+'/counts?q=private-hidden-preview').json()['all']==0
                assert len(client.get(base+'?rating=hot').json()['conversations'])==2
                detail=client.get(base+'/'+str(email));assert detail.status_code==200,detail.text
                assert len(detail.json()['messages'])==1 and 'private-hidden-preview' not in detail.text
                assert client.get(base+'/'+str(private)).status_code==404
                assert client.post(base+'/'+str(private)+'/promote-to-lead',json={}).status_code==404
                assert client.post(base+'/'+str(sms)+'/promote-to-lead',json={}).json()['alreadyLead'] is True
                assert client.get(url+'/inbound-events').json()['events']==[]
                events=client.get(url+'/inbound-events?since=2020-01-01T00:00:00Z');assert events.status_code==200,events.text
                assert len(events.json()['events'])==2 and 'private-hidden-preview' not in events.text
                for suffix,payload in [('read',None),('notes',{'body':'Forbidden'}),('calls',{'outcome':'busy'}),('assign',{'userId':current.user_id})]:
                    assert client.post(base+'/'+str(private)+'/'+suffix,json=payload).status_code==404
                assert client.post(base+'/'+str(email)+'/notes',json={'body':'Own internal note'}).status_code==201
                detail=client.get(base+'/'+str(email)).json()
                assert len(detail['messages'])==2 and detail['conversation']['lastMessageText']=='Visible personal email'
                assert client.post(base+'/'+str(sms)+'/calls',json={'outcome':'connected','durationSec':252,'notes':'Fixture call'}).status_code==201
                assert client.get(base+'/'+str(sms)).json()['conversation']['lastMessageText']=='Call completed · 4m 12s · Fixture call'
                assert client.post(base+'/'+str(sms)+'/assign',json={'userId':users[1].user_id}).status_code==404
                assert client.post(base+'/'+str(sms)+'/assign',json={'userId':current.user_id}).status_code==200
                assert len(client.get(base+'?assignee=me').json()['conversations'])==1
                assert client.post(base+'/'+str(sms)+'/read').status_code==200
                assert client.get(base+'/counts?unread=1').json()['all']==1
                with fixture_session(current.tenant_id) as session:before=session.scalar(text('SELECT count(*) FROM tw_message'))
                connection.exec_driver_sql("ALTER TABLE activity ADD CONSTRAINT fixture_no_note CHECK(detail<>'Rolled back note')")
                assert client.post(base+'/'+str(sms)+'/notes',json={'body':'Rolled back note'}).status_code==500
                with fixture_session(current.tenant_id) as session:assert session.scalar(text('SELECT count(*) FROM tw_message'))==before
                connection.exec_driver_sql('ALTER TABLE activity DROP CONSTRAINT fixture_no_note')
                from app.lead_management.inbox_ai_provider import Draft
                with patch.object(inbox_ai.provider,'enabled',return_value=True),patch.object(inbox_ai.provider,'draft_reply',return_value=Draft(body='Please confirm your preferred time.',rationale='Missing time.',confidence=80)) as draft_provider:
                    with fixture_session(current.tenant_id) as session:
                        session.execute(text("INSERT INTO activity(tenant_id,party_id,actor_type,verb,detail,payload) VALUES (:tenant,:party,'user','Email','private-activity-content',jsonb_build_object('channel','email','kind','email'))"),dict(tenant=current.tenant_id,party=party))
                    drafted=client.post(base+'/'+str(sms)+'/ai-draft',json={'channel':'email'})
                    assert drafted.status_code==200,drafted.text
                    context=draft_provider.call_args.args[0]
                    assert context['channel']=='email'
                    import json
                    serialized=json.dumps(context)
                    assert 'private-hidden-preview' not in serialized and 'private-activity-content' not in serialized
                    assert 'Visible personal email' in serialized and 'Visible SMS' in serialized
                    assert client.post(base+'/'+str(private)+'/ai-draft',json={}).status_code==404
                    with fixture_session(current.tenant_id) as session:
                        assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='inbox_reply_drafted'"))==1
                        assert session.scalar(text('SELECT count(*) FROM tw_message'))==before
                    draft_provider.side_effect=RuntimeError('private-provider-diagnostic')
                    failed=client.post(base+'/'+str(sms)+'/ai-draft',json={})
                    assert failed.status_code==503 and 'private-provider-diagnostic' not in failed.text
                    current=users[1]
                    assert client.post(base+'/'+str(sms)+'/ai-draft',json={}).status_code==404
                    current=users[0]
                with patch.object(inbox_ai.provider,'enabled',return_value=False):
                    assert client.post(base+'/'+str(sms)+'/ai-draft',json={}).status_code==404
                print('AI draft: visible cross-channel context, private mail/activity exclusion, audit, disabled/provider-error behavior and no message creation passed.')
                current=users[1]
                assert client.get(base).json()['conversations']==[]
                assert client.get(base+'/'+str(sms)).status_code==404
                current=other
                other_thread=client.get(base+'/'+str(email));assert other_thread.status_code==200,other_thread.text
                assert 'Visible personal email' not in other_thread.text and 'Own internal note' not in other_thread.text
                assert client.get(base+'/'+str(private)).status_code==200
                promotion_url=base+'/'+str(private)+'/promote-to-lead'
                assert client.post(promotion_url,json={'name':'New name','programId':str(uuid4())}).status_code==404
                promoted=client.post(promotion_url,json={'name':'New name','email':'new@example.test','phone':'9876543210','phoneCountryCode':'+91','value':'149000.25','advisorId':current.user_id})
                assert promoted.status_code==200,promoted.text
                assert not promoted.json()['alreadyLead']
                again=client.post(promotion_url,json={}).json();assert again['alreadyLead'] and again['number']==promoted.json()['number']
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT name FROM party WHERE id=:party'),dict(party=private_party))=='Private-only contact'
                    assert session.scalar(text("SELECT value FROM contact_point WHERE party_id=:party AND kind='phone'"),dict(party=private_party))=='+919876543210'
                    assert str(session.scalar(text('SELECT value FROM lead l JOIN work_item w ON w.id=l.work_item_id WHERE w.party_id=:party'),dict(party=private_party)))=='149000.25'
                    assert session.scalar(text("SELECT count(*) FROM work_item WHERE party_id=:party AND type='lead'"),dict(party=private_party))==1
                print('Inbox promotion: existing lead reuse, mailbox scope, invalid-reference rollback, exact quote/contact sync, manual-name preservation and repeat idempotency passed.')
                print('Inbox: mailbox/tenant visibility, private preview/search protection, counts/filters, notifications, own internal notes, logged calls, assignment/read and annotation rollback passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All inbox fixtures rolled back; no provider requests or messages sent.')
