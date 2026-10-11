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
from app.lead_management import database,identity,gmail_send,gmail_provider,gmail_send_provider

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
                stack.enter_context(patch.object(gmail_send,'tenant_session',fixture_session))
                token=stack.enter_context(patch.object(gmail_provider,'account_token',return_value='fixture-access'))
                send=stack.enter_context(patch.object(gmail_send_provider,'send'))
                download=stack.enter_context(patch.object(gmail_send_provider,'download',return_value=b'%PDF fixture'))
                client=TestClient(app);url='/api/lead-management/gmail/send'
                with fixture_session(current.tenant_id) as session:
                    own=session.scalar(text("INSERT INTO media_asset(tenant_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:actor,'Receipt.pdf','application/pdf',12,'https://example.test/fixture',false,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,actor=actor_ids[current.user_id]))
                    hidden=session.scalar(text("INSERT INTO media_asset(tenant_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:actor,'Private.pdf','application/pdf',12,'https://example.test/private',false,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,actor=actor_ids[other.user_id]))
                    private_parent=session.scalar(text("SELECT id FROM tw_message WHERE body='private-hidden-preview' AND conversation_id=:conv"),dict(conv=email))
                    parent=session.scalar(text("UPDATE tw_message SET provider_thread_id='thread-fixture',rfc822_message_id='<parent@example.test>',subject='Original subject' WHERE body='Visible personal email' RETURNING id"))
                    session.execute(text("INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,'email',false,'fixture-opt-out')"),dict(tenant=current.tenant_id,party=party))
                assert client.post(url,json={'to':'LEAD-INBOX','body':'Hello','mediaAssetIds':[str(hidden)]}).status_code==403
                assert client.post(url,json={'to':'LEAD-INBOX','body':'Hello','inReplyToMessageId':str(private_parent)}).status_code==400
                send.assert_not_called();download.assert_not_called()
                def accepted(*args):
                    with fixture_session(current.tenant_id) as session:
                        assert session.scalar(text("SELECT count(*) FROM tw_message WHERE direction='outbound' AND status='queued'"))==1
                        assert session.scalar(text('SELECT count(*) FROM tw_message_media'))==1
                    assert args[2]=='thread-fixture'
                    return gmail_send_provider.SendResult(True,'gmail-fixture','thread-fixture')
                send.side_effect=accepted
                result=client.post(url,json={'to':'LEAD-INBOX','body':'Reply fixture','mediaAssetIds':[str(own)],'inReplyToMessageId':str(parent)})
                assert result.status_code==200 and result.json()['ok'],result.text
                assert result.json()['from']==current.email
                with fixture_session(current.tenant_id) as session:
                    row=session.execute(text('SELECT status,subject,rfc822_message_id,gmail_account_id FROM tw_message WHERE id=:id'),dict(id=result.json()['messageId'])).mappings().one()
                    assert row['status']=='sent' and row['subject']=='Re: Original subject' and row['rfc822_message_id']
                    assert row['gmail_account_id']==account_ids[0]
                    assert session.scalar(text("SELECT count(*) FROM party_consent WHERE party_id=:party AND channel='email' AND opt_in=true"),dict(party=party))==0
                send.side_effect=None;send.return_value=gmail_send_provider.SendResult(False,error='Rejected fixture')
                rejected=client.post(url,json={'to':'LEAD-INBOX','body':'Rejected fixture','mediaAssetIds':[str(own)]})
                assert rejected.status_code==502,rejected.text
                with fixture_session(current.tenant_id) as session:
                    failed=session.scalar(text("SELECT id FROM tw_message WHERE body='Rejected fixture'"))
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=failed))=='failed'
                    assert session.scalar(text('SELECT count(*) FROM tw_message_media WHERE message_id=:id'),dict(id=failed))==0
                send.return_value=gmail_send_provider.SendResult(False,uncertain=True,error='Unconfirmed fixture')
                uncertain=client.post(url,json={'to':'LEAD-INBOX','body':'Unknown delivery','mediaAssetIds':[str(own)]})
                assert uncertain.status_code==502 and uncertain.json()['code']=='delivery_unconfirmed',uncertain.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT status FROM tw_message WHERE body='Unknown delivery'"))=='queued'
                    session.execute(text('UPDATE gmail_account SET revoked_at=now() WHERE id=:id'),dict(id=account_ids[0]))
                    session.execute(text('UPDATE gmail_account SET is_shared=true WHERE id=:id'),dict(id=account_ids[1]))
                send.return_value=gmail_send_provider.SendResult(True,'gmail-shared','thread-shared')
                shared=client.post(url,json={'to':'LEAD-INBOX','body':'Shared fallback'})
                assert shared.status_code==200 and shared.json()['from']==other.email,shared.text
                before=send.call_count
                current=users[1]
                missing=client.post(url,json={'to':'LEAD-INBOX','body':'No mailbox'})
                assert missing.status_code==503 and missing.json()['code']=='no_gmail_account',missing.text
                assert send.call_count==before
                print('Gmail: mailbox preference/fallback, private reply and file gates, MIME replies, queued evidence, honest outcomes and preserved opt-outs passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All Gmail fixtures rolled back; no real emails sent.')
