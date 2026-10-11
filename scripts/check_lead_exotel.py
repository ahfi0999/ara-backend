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
from app.lead_management import database,identity,exotel_calls,exotel_provider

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
            cfg=Settings(_env_file=None,exotel_virtual_number='+918000000000',exotel_fallback_agent_number='+919000000001')
            with patch.object(exotel_calls,'tenant_session',fixture_session),patch.object(exotel_provider,'configured',return_value=cfg),patch.object(exotel_provider,'initiate',return_value=exotel_provider.CallResult(True,call_sid='fixture-success')) as initiate:
                client=TestClient(app)
                url='/api/lead-management/exotel/call'
                result=client.post(url,json={'to':'LEAD-INBOX'})
                assert result.status_code==400 and result.json()['code']=='no_consent',result.text
                initiate.assert_not_called()
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT count(*) FROM tw_message'))==4
                    session.execute(text("INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,'calls',true,'fixture')"),dict(tenant=current.tenant_id,party=party))
                def provider_accepts(*args):
                    # Evidence of the attempt already exists before provider I/O.
                    with fixture_session(current.tenant_id) as session:
                        assert session.scalar(text("SELECT count(*) FROM tw_message WHERE channel='voice' AND status='queued'"))==1
                    return exotel_provider.CallResult(True,call_sid='fixture-success')
                initiate.side_effect=provider_accepts
                result=client.post(url,json={'to':'LEAD-INBOX'})
                assert result.status_code==200 and result.json()['exotelOk'] and result.json()['usingFallback'],result.text
                message=result.json()['messageId']
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=message))=='sent'
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE verb='Call' AND detail='Call started via team call desk'"))==1
                initiate.side_effect=None
                initiate.return_value=exotel_provider.CallResult(False,error_code='provider_rejected',error_message='Rejected')
                rejected=client.post(url,json={'to':'+919876543210'})
                assert rejected.status_code==200 and not rejected.json()['exotelOk'],rejected.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=rejected.json()['messageId']))=='failed'
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE detail='Call failed'"))==1
                initiate.return_value=exotel_provider.CallResult(False,error_code='provider_unconfirmed',error_message='Unconfirmed',uncertain=True)
                uncertain=client.post(url,json={'to':'LEAD-INBOX'})
                assert uncertain.status_code==200,uncertain.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM tw_message WHERE id=:id'),dict(id=uncertain.json()['messageId']))=='queued'
                # Simulated persistence failure leaves the pre-provider attempt.
                connection.exec_driver_sql("ALTER TABLE activity ADD CONSTRAINT fixture_call_failure CHECK(detail<>'Call started')")
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("UPDATE app_user SET phone='+919000000002' WHERE id=:id"),dict(id=current.user_id))
                initiate.return_value=exotel_provider.CallResult(True,call_sid='fixture-save-failure')
                client=TestClient(app,raise_server_exceptions=False)
                failed=client.post(url,json={'to':'LEAD-INBOX'})
                assert failed.status_code==503,failed.text
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM tw_message WHERE channel='voice' AND status='queued'"))==2
                connection.exec_driver_sql('ALTER TABLE activity DROP CONSTRAINT fixture_call_failure')
                current=users[1]
                before=initiate.call_count
                foreign=client.post(url,json={'to':'LEAD-INBOX'})
                assert foreign.status_code==400 and foreign.json()['code']=='unknown_target'
                assert initiate.call_count==before
                print('Calling: consent/tenant gates, durable queued attempts, caller fallback, provider success/failure/uncertainty and persistence-failure recovery evidence passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    exotel_calls._hits.clear()
    database.close_engine()
print('All calling fixtures rolled back; no real phone calls made.')
