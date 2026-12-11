"""Opt-in development checks. All record writes roll back; sign-in accounts are mocked."""
import os
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session
from app import simple_leads as leads, lead_conversion as conversion
from app.auth import Principal
from app.orm import engine
from app.lead_management.database import tenant_session, default_tenant

pytestmark = pytest.mark.skipif(os.getenv('LEADS_DB_TESTS') != '1', reason='Opt-in development database check')


def test_website_and_whatsapp_create_one_lead_per_contact(monkeypatch):
    from uuid import uuid4
    from app.config import Settings
    from app.lead_management import intake, twilio_webhook
    tenant=default_tenant()
    with tenant_session(tenant) as session:
        transaction=session.begin_nested()
        try:
            @contextmanager
            def current(_): yield session
            monkeypatch.setattr(intake,'tenant_session',current)
            monkeypatch.setattr(intake,'default_tenant',lambda:tenant)
            unique=uuid4().hex
            phone='+1555'+str(int(unique[:8],16)).zfill(10)
            body=intake.IntakeBody(name='Rollback intake',email=unique+'@example.invalid',phone=phone)
            first=intake.capture(body,'test')
            second=intake.capture(body,'test')
            assert first['number']==second['number'] and second['alreadyLead']
            monkeypatch.setattr(twilio_webhook,'tenant_session',current)
            monkeypatch.setattr(twilio_webhook,'default_tenant',lambda:tenant)
            monkeypatch.setattr(twilio_webhook,'get_settings',lambda:Settings(_env_file=None,twilio_whatsapp_from='+15551234567'))
            form={'MessageSid':'SM'+unique,'From':'whatsapp:'+phone,'To':'whatsapp:+15551234567','Body':'Course enquiry'}
            twilio_webhook.process(form)
            twilio_webhook.process(form)
            assert session.scalar(text('SELECT count(*) FROM tw_message WHERE tenant_id=:tenant AND provider_message_id=:sid'),dict(tenant=tenant,sid=form['MessageSid']))==1
            assert session.scalar(text("SELECT count(*) FROM work_item w JOIN party p ON p.id=w.party_id WHERE w.tenant_id=:tenant AND p.email=:email AND w.type='lead'"),dict(tenant=tenant,email=body.email))==1
            # Receiving WhatsApp does not overwrite the original acquisition source.
            assert session.scalar(text('SELECT source FROM lead WHERE work_item_id=:id'),dict(id=first['id']))=='Website'
            form=dict(form,MessageSid='SM'+uuid4().hex,From='whatsapp:+1666'+str(int(unique[:8],16)).zfill(10))
            twilio_webhook.process(form)
            assert session.scalar(text("SELECT count(*) FROM lead l JOIN work_item w ON w.id=l.work_item_id JOIN party p ON p.id=w.party_id WHERE l.tenant_id=:tenant AND p.phone=:phone AND l.source='WhatsApp'"),dict(tenant=tenant,phone=form['From'][9:]))==1
        finally: transaction.rollback()


def test_lead_create_edit_metrics_and_history_are_compatible_with_existing_schema(monkeypatch):
    tenant = default_tenant()
    with tenant_session(tenant) as session:
        transaction = session.begin_nested()
        try:
            row = session.execute(text('SELECT id,tenant_id,name,email,role,active FROM app_user WHERE tenant_id=:tenant AND active LIMIT 1'), {'tenant':tenant}).mappings().one()
            user = SimpleNamespace(user_id=str(row['id']),tenant_id=tenant,name=row['name'])
            @contextmanager
            def current(_): yield session
            monkeypatch.setattr(leads,'tenant_session',current)
            result = leads.create(leads.LeadBody(name='Rollback lead test',email='lead-test@example.invalid',source='Email'),user)
            identifier = UUID(result['id'])
            found = leads.load_lead(session,user,identifier)
            assert found['source']=='Email'
            leads.edit(identifier,leads.LeadBody(name='Updated rollback test',phone='+919876543210',source='WhatsApp',status='interested'),user)
            found=leads.load_lead(session,user,identifier)
            assert found['name']=='Updated rollback test'
            assert found['source']=='WhatsApp'
            assert found['email'] is None
            assert len(leads.history(identifier,user))==2
            result=leads.workspace(user)
            assert result['metrics']['total']==sum(result['metrics']['sources'].values())
            assert any(str(l['id'])==str(identifier) for l in result['leads'])
        finally: transaction.rollback()


def test_conversion_creates_one_enrollment_and_retry_uses_receipt(monkeypatch):
    with engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ['User','TrainerProfile','TrainingProgram','TrainingBatch','Enrollment','LeadConversion','CRM']:
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING ALL) ON COMMIT DROP')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE trainee_id_sequence')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE test_enrollment_id')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE test_crm_id')
            connection.exec_driver_sql('ALTER TABLE "CRM" ALTER COLUMN id SET DEFAULT nextval(\'test_crm_id\')')
            connection.exec_driver_sql('ALTER TABLE "Enrollment" ALTER COLUMN id SET DEFAULT nextval(\'test_enrollment_id\')')
            connection.exec_driver_sql('''INSERT INTO "TrainingProgram" (id,title,description,picture,"updatedAt") VALUES (1,'Test course','','',now())''')
            connection.exec_driver_sql('''INSERT INTO "TrainingBatch" (id,name,"trainingProgramId",status,capacity)
                VALUES (2,'Test batch',1,'RUNNING',20)''')
            session=Session(bind=connection)
            @contextmanager
            def uow():
                yield session
                session.flush()
            monkeypatch.setattr(conversion,'unit_of_work',uow)
            monkeypatch.setattr(conversion,'roles_list',lambda:[{'id':'trainee-role','name':'trainee'}])
            monkeypatch.setattr(conversion,'management_get',lambda *args:[{'user_id':'test-user','name':'Test user','email':'test@example.invalid'}])
            monkeypatch.setattr(conversion,'management_list',lambda *args:[{'id':'trainee-role','name':'trainee'}])
            monkeypatch.setattr(conversion,'management_write',lambda *args:pytest.fail('Unexpected identity write'))
            args=({'id':'test-lead','name':'Test user','email':'test@example.invalid','source':'Email'},'test-tenant',1,2,Principal(subject='test-admin',permissions=frozenset()))
            first=conversion.enroll_lead(*args)
            second=conversion.enroll_lead(*args)
            assert first['enrollmentId']==second['enrollmentId']
            assert connection.exec_driver_sql('SELECT count(*) FROM "Enrollment"').scalar()==1
            assert connection.exec_driver_sql('SELECT count(*) FROM "LeadConversion"').scalar()==1
            assert connection.exec_driver_sql('SELECT "trainingBatchId" FROM "Enrollment"').scalar()==2
            assert first['snapshot']['source']=='Email'
            crm = connection.exec_driver_sql('SELECT * FROM "CRM"').mappings().one()
            assert crm['userId'] == 'test-user'
            assert crm['enrollmentId'] == first['enrollmentId']
            # Retrying conversion must preserve real financial details.
            connection.exec_driver_sql('UPDATE "CRM" SET "totalFee"=10000,paid=2500,due=7500')
            session.expire_all()
            conversion.enroll_lead(*args)
            assert connection.exec_driver_sql('SELECT paid FROM "CRM"').scalar() == 2500
            assert connection.exec_driver_sql('SELECT count(*) FROM "CRM"').scalar() == 1
            session.close()
        finally: transaction.rollback()


def test_interakt_meta_and_website_retries_share_one_contact(monkeypatch):
    from uuid import uuid4
    from app.config import Settings
    from app.lead_management import intake, lead_source_webhooks as hooks
    tenant=default_tenant()
    with tenant_session(tenant) as session:
        transaction=session.begin_nested()
        try:
            @contextmanager
            def current(_): yield session
            monkeypatch.setattr(intake,'tenant_session',current)
            monkeypatch.setattr(intake,'default_tenant',lambda:tenant)
            number='1555'+str(int(uuid4().hex[:8],16)).zfill(10)
            event={'type':'message_received','data':{'customer':{'channel_phone_number':number,'traits':{'name':'Rollback source test'}},'message':{'id':'test-event','message':'Course enquiry'}}}
            hooks.interakt(event)
            hooks.interakt(event)
            monkeypatch.setattr(hooks,'get_settings',lambda:Settings(_env_file=None,meta_whatsapp_business_account_id='111',meta_whatsapp_phone_number_id='222'))
            hooks.meta({'object':'whatsapp_business_account','entry':[{'id':'111','changes':[{'field':'messages','value':{'metadata':{'phone_number_id':'222'},'messages':[{'id':'wamid.test','from':number,'type':'text','text':{'body':'Course enquiry'}}]}}]}]})
            result=intake.capture(intake.IntakeBody(name='Rollback source test',phone='+'+number),'test')
            assert result['alreadyLead']
            assert session.scalar(text("SELECT count(*) FROM lead l JOIN work_item w ON w.id=l.work_item_id JOIN party p ON p.id=w.party_id WHERE l.tenant_id=:tenant AND p.phone=:phone"),dict(tenant=tenant,phone='+'+number))==1
        finally: transaction.rollback()


def test_connection_settings_save_encrypt_reload_and_isolate_tenant(monkeypatch):
    from uuid import uuid4
    from app import lead_connection_store as store
    from app.lead_management import database
    tenant=str(uuid4())
    with engine().connect() as connection:
        transaction=connection.begin()
        try:
            session=Session(bind=connection)
            @contextmanager
            def uow():
                yield session
                session.flush()
            monkeypatch.setattr(store,'unit_of_work',uow)
            monkeypatch.setattr(database,'default_tenant',lambda:tenant)
            store.save_settings(tenant,{'intake_api_key':'fixture-private','lead_public_base_url':'https://test.example.com'})
            raw=connection.execute(text('SELECT payload FROM "LeadConnectionSettings" WHERE "tenantId"=:tenant'),{'tenant':tenant}).scalar()
            assert raw and 'fixture-private' not in raw
            assert store.get_settings().intake_api_key=='fixture-private'
            store.save_settings(tenant,{'lead_public_base_url':'https://changed.example.com'})
            assert store.get_settings().intake_api_key=='fixture-private'
            assert store.get_settings().lead_public_base_url=='https://changed.example.com'
            from fastapi import HTTPException
            with pytest.raises(HTTPException): store.save_settings(str(uuid4()),{'intake_api_key':'other'})
            session.close()
        finally: transaction.rollback()
