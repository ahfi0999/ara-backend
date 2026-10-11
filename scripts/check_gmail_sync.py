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
from app.lead_management import database,identity,gmail_sync,inbox_reads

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
            from app.config import Settings
            import base64
            cfg=Settings(_env_file=None,gmail_internal_domain='internal.test')
            message=dict(id='gmailfixture001',threadId='threadfixture001',internalDate='1700000000000',labelIds=['INBOX'],payload=dict(mimeType='multipart/mixed',headers=[dict(name='From',value='Contact <contact@example.test>'),dict(name='To',value=current.email),dict(name='Subject',value='Private subject')],parts=[dict(mimeType='text/plain',body=dict(data=base64.urlsafe_b64encode(b'Private body').decode())),dict(mimeType='application/pdf',filename='receipt.pdf',body=dict(attachmentId='attachment001',size=12))]))
            with ExitStack() as stack:
                stack.enter_context(patch.object(gmail_sync,'tenant_session',fixture_session))
                stack.enter_context(patch.object(inbox_reads,'tenant_session',fixture_session))
                get=stack.enter_context(patch.object(gmail_sync,'get',return_value=message))
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("INSERT INTO party(tenant_id,kind,name,is_system) VALUES (:tenant,'org','System',true)"),dict(tenant=current.tenant_id))
                    session.execute(text("INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,'email',false,'fixture-optout')"),dict(tenant=current.tenant_id,party=party))
                    account=dict(session.execute(text('SELECT id,email,refresh_token,history_id,is_shared FROM gmail_account WHERE id=:id'),dict(id=account_ids[0])).mappings().one())
                assert gmail_sync.ingest(current.tenant_id,account,'fixture-token',message['id'],cfg)
                assert not gmail_sync.ingest(current.tenant_id,account,'fixture-token',message['id'],cfg)
                get.assert_called_once()
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM media_asset WHERE source='gmail_attachment'"))==1
                    assert session.scalar(text('SELECT unread_count FROM tw_conversation WHERE id=:id'),dict(id=email))==3
                    assert session.scalar(text("SELECT count(*) FROM party_consent WHERE channel='email' AND opt_in=true"))==0
                    assert session.scalar(text("SELECT detail FROM activity WHERE channel='email'"))=='Email received'
                client=TestClient(app);detail=client.get('/api/lead-management/twilio/conversations/'+str(email))
                assert detail.status_code==200,detail.text
                assert 'Private body' in detail.text
                original=current;current=other
                hidden=client.get('/api/lead-management/twilio/conversations/'+str(email))
                assert hidden.status_code==200 and 'Private body' not in hidden.text,hidden.text
                current=original
                gmail_sync.watermark(current.tenant_id,account,'12345')
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT history_id FROM gmail_account WHERE id=:id'),dict(id=account['id']))=='12345'
                unknown=dict(message,id='gmailfixture002',payload={**message['payload'],'headers':[dict(name='From',value='stranger@example.test'),dict(name='To',value=current.email)]})
                get.return_value=unknown
                assert not gmail_sync.ingest(current.tenant_id,account,'fixture-token',unknown['id'],cfg)
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM party WHERE email='stranger@example.test'"))==0
                    session.execute(text('UPDATE gmail_account SET revoked_at=now() WHERE id=:id'),dict(id=account['id']))
                from fastapi import HTTPException
                try:gmail_sync.ingest(current.tenant_id,account,'fixture-token',unknown['id'],cfg)
                except HTTPException as error:assert error.status_code==409
                else:raise AssertionError('Revoked account was accepted')
                print('Gmail synchronization: idempotent imports, private mailbox reads, lazy attachments, generic timeline entries, preserved opt-outs, cursor updates and disconnect races passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All Gmail sync fixtures rolled back; no real mailbox was accessed.')
