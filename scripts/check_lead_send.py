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
from app.lead_management import database,identity,inbox_send,twilio_provider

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
            cfg=Settings(_env_file=None,twilio_account_sid='AC'+'1'*32,twilio_auth_token='fixture',twilio_sms_from='+919000000001',twilio_whatsapp_from='+919000000002',twilio_webhook_url='https://example.test/api/webhooks/twilio')
            with patch.object(inbox_send,'tenant_session',fixture_session),patch.object(twilio_provider,'configured',return_value=cfg),patch.object(twilio_provider,'send') as send:
                client=TestClient(app);url='/api/lead-management/twilio'
                with fixture_session(current.tenant_id) as session:
                    own=session.scalar(text("INSERT INTO media_asset(tenant_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:actor,'Image.png','image/png',5,'https://example.test/fixture',false,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,actor=actor_ids[current.user_id]))
                    hidden=session.scalar(text("INSERT INTO media_asset(tenant_id,uploaded_by,filename,content_type,size_bytes,blob_url,is_library,source) VALUES (:tenant,:actor,'Private.png','image/png',5,'https://example.test/private',false,'user_upload') RETURNING id"),dict(tenant=current.tenant_id,actor=actor_ids[other.user_id]))
                    web=session.scalar(text("INSERT INTO tw_conversation(tenant_id,party_id,channel) VALUES (:tenant,:party,'web') RETURNING id"),dict(tenant=current.tenant_id,party=party))
                    session.execute(text("INSERT INTO wa_template(tenant_id,content_sid,friendly_name,language,approval_status,types,variables) VALUES (:tenant,:sid,'Fixture','en','approved','{}','{}')"),dict(tenant=current.tenant_id,sid='HX'+'1'*32))
                result=client.post(url+'/send',json={'channel':'sms','to':'LEAD-INBOX','body':'Blocked','mediaAssetIds':[str(hidden)]})
                assert result.status_code==403,result.text
                send.assert_not_called()
                assert client.post(url+'/send',json={'channel':'whatsapp','to':'LEAD-INBOX','contentSid':'HX'+'2'*32}).status_code==400
                def accepted(*args):
                    with fixture_session(current.tenant_id) as session:
                        assert session.scalar(text("SELECT count(*) FROM tw_message WHERE direction='outbound' AND status='queued'"))==1
                        assert session.scalar(text('SELECT count(*) FROM tw_message_media'))==1
                    assert '&tenant='+current.tenant_id in args[4][0]
                    assert '/api/media/fetch/' in args[4][0]
                    return twilio_provider.SendResult(True,sid='SMaccepted')
                send.side_effect=accepted
                result=client.post(url+'/send',json={'channel':'sms','to':'LEAD-INBOX','body':'Sent fixture','mediaAssetIds':[str(own)]})
                assert result.status_code==200 and result.json()['ok'],result.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=result.json()['messageId']))=='sent'
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE detail='Sent: Sent fixture'"))==1
                send.side_effect=None;send.return_value=twilio_provider.SendResult(False,error_code='rejected',error_message='Rejected')
                failed=client.post(url+'/conversations/'+str(sms)+'/messages',json={'body':'Rejected fixture','mediaAssetIds':[str(own)]})
                assert failed.status_code==200 and not failed.json()['ok'],failed.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM tw_message_media WHERE message_id=:id'),dict(id=failed.json()['messageId']))==0
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE detail='Failed: Rejected fixture'"))==1
                    assert session.scalar(text('SELECT last_message_text FROM tw_conversation WHERE id=:id'),dict(id=sms))=='Sent fixture'
                send.return_value=twilio_provider.SendResult(False,error_code='unconfirmed',error_message='Unconfirmed',uncertain=True)
                unknown=client.post(url+'/send',json={'channel':'sms','to':'LEAD-INBOX','body':'Unconfirmed fixture','mediaAssetIds':[str(own)]})
                assert unknown.status_code==200,unknown.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=unknown.json()['messageId']))=='queued'
                    assert session.scalar(text('SELECT count(*) FROM tw_message_media WHERE message_id=:id'),dict(id=unknown.json()['messageId']))==1
                send.return_value=twilio_provider.SendResult(True,sid='SMtemplate')
                template=client.post(url+'/send',json={'channel':'whatsapp','to':'LEAD-INBOX','contentSid':'HX'+'1'*32,'contentVariables':{'1':'Course'}})
                assert template.status_code==200 and template.json()['ok'],template.text
                assert send.call_args.args[5]=='HX'+'1'*32
                before=send.call_count
                reply=client.post(url+'/conversations/'+str(web)+'/messages',json={'body':'Website reply'})
                assert reply.status_code==200 and reply.json()['ok'] and send.call_count==before,reply.text
                assert client.post(url+'/conversations/'+str(web)+'/messages',json={'body':'Attachment','mediaAssetIds':[str(own)]}).status_code==400
                assert client.post(url+'/conversations/'+str(private)+'/messages',json={'body':'Forbidden'}).status_code==404
                current=users[1]
                assert client.post(url+'/conversations/'+str(sms)+'/messages',json={'body':'Forbidden'}).status_code==404
                assert send.call_count==before
                print('Messaging: private-file and tenant gates, approved templates, queued evidence/attachment pinning, truthful success/failure/uncertainty and provider-free website replies passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All messaging fixtures rolled back; no real messages sent.')
