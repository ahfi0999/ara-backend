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
from app.lead_management import database,identity,twilio_webhook

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','audit_log','campaign','campaign_recipient')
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
            from urllib.parse import urlencode
            import base64,hashlib,hmac
            cfg=Settings(_env_file=None,twilio_account_sid='AC'+'1'*32,twilio_auth_token='fixture-secret',twilio_sms_from='+919000000001',twilio_whatsapp_from='+919000000002',twilio_webhook_url='https://example.test/api/webhooks/twilio')
            with fixture_session(current.tenant_id) as session:
                session.execute(text("INSERT INTO party(tenant_id,kind,name,is_system) VALUES (:tenant,'org','System',true)"),dict(tenant=current.tenant_id))
            with patch.object(twilio_webhook,'tenant_session',fixture_session),patch.object(twilio_webhook,'default_tenant',return_value=current.tenant_id),patch.object(twilio_webhook,'get_settings',return_value=cfg),patch('app.lead_management.media_streams.get_settings',return_value=cfg):
                client=TestClient(app)
                url='/api/lead-management/webhooks/twilio'
                def post(form):
                    signature=base64.b64encode(hmac.new(cfg.twilio_auth_token.encode(),(cfg.twilio_webhook_url+''.join(k+form[k] for k in sorted(form))).encode(),hashlib.sha1).digest()).decode()
                    return client.post(url,content=urlencode(form),headers={'content-type':'application/x-www-form-urlencoded','x-twilio-signature':signature})
                form=dict(AccountSid=cfg.twilio_account_sid,MessageSid='SM'+'2'*32,From='+919876543210',To=cfg.twilio_sms_from,Body='STOP',NumMedia='1',MediaUrl0='https://api.twilio.com/2010-04-01/Accounts/'+cfg.twilio_account_sid+'/Messages/SM'+'2'*32+'/Media/ME'+'3'*32,MediaContentType0='image/png')
                result=post(form);assert result.status_code==200,result.text
                assert post(form).status_code==200
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM tw_message WHERE provider_message_id=:sid'),dict(sid=form['MessageSid']))==1
                    assert session.scalar(text('SELECT unread_count FROM tw_conversation WHERE id=:id'),dict(id=sms))==3
                    assert session.scalar(text("SELECT count(*) FROM media_asset WHERE source='twilio_inbound'"))==1
                    assert session.scalar(text("SELECT opt_in FROM party_consent WHERE party_id=:party AND channel='sms' AND valid_to IS NULL"),dict(party=party)) is False
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE detail='Received: STOP'"))==1
                start=dict(form,MessageSid='SM'+'4'*32,Body='START',NumMedia='0')
                assert post(start).status_code==200
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT opt_in FROM party_consent WHERE party_id=:party AND channel='sms' AND valid_to IS NULL"),dict(party=party)) is True
                    message=session.scalar(text("INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,body,provider_message_id,status) VALUES (:tenant,:conv,'outbound','sms','Fixture',:sid,'sent') RETURNING id"),dict(tenant=current.tenant_id,conv=sms,sid='SM'+'5'*32))
                    campaign=session.scalar(text("INSERT INTO campaign(tenant_id,name,content_sid,created_by) VALUES (:tenant,'Fixture',:sid,:actor) RETURNING id"),dict(tenant=current.tenant_id,sid='HX'+'1'*32,actor=actor_ids[current.user_id]))
                    session.execute(text("INSERT INTO campaign_recipient(tenant_id,campaign_id,party_id,status,tw_message_id) VALUES (:tenant,:campaign,:party,'sent',:message)"),dict(tenant=current.tenant_id,campaign=campaign,party=party,message=message))
                status=dict(AccountSid=cfg.twilio_account_sid,MessageSid='SM'+'5'*32,MessageStatus='read')
                assert post(status).status_code==200
                assert post(dict(status,MessageStatus='sent')).status_code==200
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=message))=='read'
                    assert session.scalar(text('SELECT status FROM campaign_recipient WHERE tw_message_id=:id'),dict(id=message))=='read'
                # Failure rolls back message, unread, media and consent together.
                connection.exec_driver_sql("ALTER TABLE activity ADD CONSTRAINT fixture_received_failure CHECK(detail<>'Received: CANCEL')")
                client=TestClient(app,raise_server_exceptions=False)
                retry=dict(form,MessageSid='SM'+'6'*32,Body='CANCEL',NumMedia='0')
                assert post(retry).status_code==500
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM tw_message WHERE provider_message_id=:sid'),dict(sid=retry['MessageSid']))==0
                    assert session.scalar(text("SELECT opt_in FROM party_consent WHERE party_id=:party AND channel='sms' AND valid_to IS NULL"),dict(party=party)) is True
                connection.exec_driver_sql('ALTER TABLE activity DROP CONSTRAINT fixture_received_failure')
                assert post(retry).status_code==200
                assert post(dict(form,MessageSid='SM'+'7'*32,To='+919000000099')).status_code==403
                assert post(dict(form,AccountSid='AC'+'9'*32)).status_code==403
                print('Twilio webhook: signed forms, retry idempotency, media/unread/activity, STOP/START history, monotonic campaign status and atomic failure/retry passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    twilio_webhook._hits.clear()
    database.close_engine()
print('Webhook fixtures rolled back; no provider requests made.')
