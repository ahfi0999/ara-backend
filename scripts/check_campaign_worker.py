"""Campaign queue operations on TEMP tables; delivery worker never runs."""
from contextlib import contextmanager
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.lead_management import database,identity,campaign_worker,twilio_provider,triggers

@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),dict(tenant=tenant))
        yield session

try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('party','party_role','app_user','work_item','lead','wa_template','campaign','campaign_recipient','campaign_trigger','campaign_trigger_fire','tw_conversation','tw_message','party_consent'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant()) WITH CHECK (tenant_id=current_tenant())')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            users=[identity.LeadIdentity(user_id=str(uuid4()),tenant_id=str(uuid4()),email='fixture@example.test',name='Fixture',role='admin',active=True) for _ in range(2)]
            current=users[0];app.dependency_overrides[identity.resolve_identity]=lambda:current
            sid='HX'+'1'*32
            leads=[]
            for user in users:
                with fixture_session(user.tenant_id) as session:
                    actor=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Fixture operator') RETURNING id"),dict(tenant=user.tenant_id))
                    session.execute(text("INSERT INTO app_user(id,tenant_id,party_id,email,name,role) VALUES (:id,:tenant,:party,:email,'Fixture','admin')"),dict(id=user.user_id,tenant=user.tenant_id,party=actor,email=user.email))
                    session.execute(text("INSERT INTO wa_template(tenant_id,content_sid,friendly_name,approval_status,language) VALUES (:tenant,:sid,'Fixture','approved','en')"),dict(tenant=user.tenant_id,sid=sid))
                    for index in range(3):
                        party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,city,phone) VALUES (:tenant,'person',:name,:city,'+919876543210') RETURNING id"),dict(tenant=user.tenant_id,name=f'Fixture {index}',city='Bengaluru' if index<2 else 'Hyderabad'))
                        work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,:number,'lead',:party) RETURNING id"),dict(tenant=user.tenant_id,number=f'LEAD-CAMP-{index}',party=party))
                        session.execute(text("INSERT INTO lead(tenant_id,work_item_id,score,value) VALUES (:tenant,:work,:score,149000)"),dict(tenant=user.tenant_id,work=work,score=50+index))
                        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role,valid_to) VALUES (:tenant,:party,'lead',CASE WHEN :index=2 THEN CURRENT_DATE ELSE NULL END)"),dict(tenant=user.tenant_id,party=party,index=index))
                        if user==users[0]:leads.append((party,work))
            from app.config import Settings
            cfg=Settings(_env_file=None,twilio_whatsapp_from='+919000000000')
            with patch.object(campaign_worker,'tenant_session',fixture_session),patch.object(campaign_worker,'default_tenant',lambda:current.tenant_id),patch.object(twilio_provider,'configured',return_value=cfg),patch.object(twilio_provider,'send') as send:
                with fixture_session(current.tenant_id) as session:
                    campaign=session.scalar(text("INSERT INTO campaign(tenant_id,name,channel,content_sid,content_variable_bindings,audience,status,send_rate_per_sec,daily_cap) VALUES (:tenant,'Fixture dispatch','whatsapp',:sid,CAST(:bindings AS jsonb),'{}','running',1,1) RETURNING id"),dict(tenant=current.tenant_id,sid=sid,bindings='{"1":"{{party.name}}"}'))
                    for index,(party,work) in enumerate(leads):
                        session.execute(text("INSERT INTO campaign_recipient(tenant_id,campaign_id,party_id,work_item_id,status,queued_at) VALUES (:tenant,:campaign,:party,:work,'pending',now()+interval '1 second'*:index)"),dict(tenant=current.tenant_id,campaign=campaign,party=party,work=work,index=index))
                        session.execute(text("INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,'whatsapp',:opt,'fixture')"),dict(tenant=current.tenant_id,party=party,opt=index!=0))
                def accepted(*args,**kwargs):
                    with fixture_session(current.tenant_id) as session:
                        assert session.scalar(text("SELECT count(*) FROM campaign_recipient WHERE status='sending' AND tw_message_id IS NOT NULL"))==1
                        assert session.scalar(text("SELECT count(*) FROM tw_message WHERE status='queued'"))==1
                    assert kwargs['variables']=={'1':'Fixture 1'}
                    return twilio_provider.SendResult(True,sid='SM'+'1'*32)
                send.side_effect=accepted
                result=campaign_worker.dispatch();assert result['sent']==1 and result['skipped']==1,result
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM campaign WHERE id=:id'),dict(id=campaign))=='paused'
                    assert session.scalar(text("SELECT count(*) FROM campaign_recipient WHERE status='pending'"))==1
                    session.execute(text("UPDATE campaign SET daily_cap=NULL,status='running' WHERE id=:id"),dict(id=campaign))
                send.side_effect=None;send.return_value=twilio_provider.SendResult(False,uncertain=True,error_code='provider_unconfirmed',error_message='Unconfirmed')
                result=campaign_worker.dispatch();assert result['unconfirmed']==1,result
                before=send.call_count
                with fixture_session(current.tenant_id) as session:
                    session.execute(text("UPDATE campaign_recipient SET sending_at=now()-interval '11 minutes' WHERE status='sending'"))
                campaign_worker.dispatch();assert send.call_count==before
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text("SELECT count(*) FROM campaign_recipient WHERE status='sending'"))==1
                    assert session.scalar(text('SELECT status FROM campaign WHERE id=:id'),dict(id=campaign))=='running'
                    session.execute(text("UPDATE campaign_recipient SET status='failed' WHERE status='sending'"))
                campaign_worker.dispatch()
                with fixture_session(current.tenant_id) as session:
                    assert session.scalar(text('SELECT status FROM campaign WHERE id=:id'),dict(id=campaign))=='completed'
                current=users[1]
                assert campaign_worker.dispatch()['sent']==0
                assert send.call_count==before
                print('Campaign worker: consent skips, resolved variables, durable pre-send message, exact daily cap, tenant isolation and no uncertain-send retries passed.')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All campaign dispatch fixtures rolled back; Twilio was mocked.')
