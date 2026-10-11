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
from app.lead_management import database,identity,intake,website_chat

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            tables=('party','app_user','work_item','lead','tw_conversation','tw_message','gmail_account','wa_template','tw_message_media','media_asset','activity','program','contact_point','party_role','party_consent','lead_task','lead_score_signal','enrolment','course_assignment','course','batch_assignment','cohort','audit_log','web_chat_session','campaign_trigger','campaign_trigger_fire','campaign','campaign_recipient')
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
                session.execute(text("INSERT INTO party(tenant_id,kind,name,is_system) VALUES (:tenant,'org','System',true)"),dict(tenant=current.tenant_id))
            from app.config import Settings
            cfg=Settings(_env_file=None,intake_api_key='fixture')
            with ExitStack() as stack:
                for module in (intake,website_chat):
                    stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                    stack.enter_context(patch.object(module,'default_tenant',lambda:current.tenant_id))
                stack.enter_context(patch.object(website_chat,'get_settings',return_value=cfg))
                emitted=stack.enter_context(patch.object(intake,'emit_event'))
                client=TestClient(app);base='/api/lead-management';headers={'x-intake-key':'fixture'}
                website_chat._hits.clear()
                # Call capture directly first so an unexpected SQL failure is not hidden by the public opaque response.
                created=intake.capture(intake.IntakeBody(name='Website visitor',email='visitor@example.test',phone='9876543210',phoneCountryCode='+91',leadType='ai_advisor',metadata={'advisorQuestion':'Please help','advisorRecommendation':'Private AI context'}),'fixture')
                token=created['webChat']['token'];conv=created['webChat']['conversationId'];chat_headers={**headers,'x-chat-token':token}
                emitted.assert_called_once()
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM contact_point WHERE value IN ('visitor@example.test','+919876543210')"))==2
                    assert session.scalar(text("SELECT count(*) FROM party_consent WHERE source='web_form:web'"))==3
                    assert session.scalar(text('SELECT token_hash FROM web_chat_session WHERE conversation_id=:conv'),dict(conv=conv))!=token
                    session.execute(text("INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,status) VALUES (:tenant,:conv,'outbound','web','message','Human reply','sent')"),dict(tenant=current.tenant_id,conv=conv))
                    session.execute(text("INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,status) VALUES (:tenant,:conv,'outbound','web','note','Private note','sent')"),dict(tenant=current.tenant_id,conv=conv))
                polled=client.post(base+'/website-chat/poll',headers=chat_headers)
                assert polled.status_code==200,polled.text
                assert {row['body'] for row in polled.json()['messages']}=={'Please help','Human reply'}
                sent=client.post(base+'/website-chat/send',headers=chat_headers,json={'body':'Thanks'})
                assert sent.status_code==201,sent.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT unread_count FROM tw_conversation WHERE id=:conv'),dict(conv=conv))==2
                    assert session.scalar(text('SELECT last_message_text FROM tw_conversation WHERE id=:conv'),dict(conv=conv))=='Thanks'
                saved=current;current=users[1]
                assert client.post(base+'/website-chat/poll',headers=chat_headers).status_code==401
                current=saved
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("UPDATE web_chat_session SET expires_at=now()-interval '1 second' WHERE conversation_id=:conv"),dict(conv=conv))
                assert client.post(base+'/website-chat/send',headers=chat_headers,json={'body':'Expired'}).status_code==401
                result=client.post(base+'/leads/intake',headers=headers,json={'name':'Form visitor','email':'form@example.test'})
                assert result.status_code==200 and 'number' in result.json(),result.text
                before=emitted.call_count
                with patch.object(intake,'create_session',side_effect=RuntimeError('fixture rollback')):
                    failed=client.post(base+'/leads/intake',headers=headers,json={'name':'Must roll back','email':'rollback@example.test','leadType':'ai_advisor'})
                    assert failed.json()=={'ok':True}
                assert emitted.call_count==before
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM party WHERE email='rollback@example.test'"))==0
                print('Website intake and chat: canonical contacts, consent, hashed tokens, private-context filtering, tenant/expiry checks and atomic rollback passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All website fixtures rolled back; no real notifications sent.')
