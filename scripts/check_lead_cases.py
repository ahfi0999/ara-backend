"""Support case and notification checks on rolled-back PostgreSQL TEMP tables."""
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
from app.lead_management import database,identity,cases,notifications,lead_create,lead_purge,lead_lifecycle,interakt

tenant_a,tenant_b=str(uuid4()),str(uuid4())


@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),{'tenant':tenant})
        yield session


try:
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('party','party_role','app_user','work_item','support_case','activity','audit_log','lead','enrolment','slack_rule','slack_delivery_log','contact_point','party_consent','program','stack','agent_assignment','lead_score_signal','interakt_account'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant() OR current_tenant() IS NULL) WITH CHECK (tenant_id=current_tenant() OR current_tenant() IS NULL)')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_support_case')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_lead')
            # Override every serial default in TEMP tables so production sequences never advance.
            defaults=connection.execute(text("""SELECT c.relname,a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid=c.oid
                JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relnamespace=pg_my_temp_schema()
                AND pg_get_expr(d.adbin,d.adrelid) LIKE 'nextval(%'""")).all()
            for index,(table,column) in enumerate(defaults):
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE fixture_serial_{index}')
                connection.exec_driver_sql(f'''ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT nextval('pg_temp.fixture_serial_{index}')''')
            for child,column,parent,delete in [('contact_point','party_id','party','CASCADE'),('party_consent','party_id','party','CASCADE'),('party_role','party_id','party','CASCADE'),('work_item','party_id','party','NO ACTION'),('app_user','party_id','party','NO ACTION'),('support_case','party_id','party','NO ACTION'),('lead','work_item_id','work_item','CASCADE')]:
                connection.exec_driver_sql(f'ALTER TABLE pg_temp."{child}" ADD CONSTRAINT fixture_fk_{child}_{column} FOREIGN KEY("{column}") REFERENCES pg_temp."{parent}"(id) ON DELETE {delete}')
            users=[]
            for tenant in (tenant_a,tenant_b):
                with fixture_session(tenant) as session:
                    party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,email,is_internal) VALUES (:tenant,'person','Fixture actor',:email,true) RETURNING id"),dict(tenant=tenant,email=tenant+'@example.test'))
                    user=session.scalar(text("INSERT INTO app_user(tenant_id,party_id,email,name,role,active) VALUES (:tenant,:party,:email,'Fixture actor','admin',true) RETURNING id"),dict(tenant=tenant,party=party,email=tenant+'@example.test'))
                    users.append(identity.LeadIdentity(user_id=str(user),tenant_id=tenant,email=tenant+'@example.test',name='Fixture actor',role='admin',active=True))
            current=users[0]
            app.dependency_overrides[identity.resolve_identity]=lambda:current
            with ExitStack() as stack:
                for module in (cases,notifications,lead_create,lead_purge,lead_lifecycle,interakt):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                delivery=stack.enter_context(patch.object(notifications,'post_to_slack',return_value={'httpStatus':200,'ok':True,'response':'ok'}))
                sync=stack.enter_context(patch.object(interakt,'sync_lead',side_effect=lambda key,lead:dict(status='synced',number=lead['number']) if interakt.build_payload(lead) else dict(status='skipped',number=lead['number'],reason='no phone number')))
                client=stack.enter_context(TestClient(app))
                with fixture_session(tenant_a) as session:
                    actor=session.scalar(text('SELECT party_id FROM app_user WHERE id=:id'),dict(id=current.user_id))
                    for event in ('case.opened','case.closed'):
                        session.execute(text("INSERT INTO slack_rule(tenant_id,name,event_type,enabled,webhook_url,filter) VALUES (:tenant,'Fixture rule',:event,true,'https://hooks.slack.com/services/fixture','{}'::jsonb)"),dict(tenant=tenant_a,event=event))
                payload=dict(name='Fixture requester',email='requester@example.test',phone='1234567890',subject='Fixture case',category='billing',priority=2,assigneeId=current.user_id)
                created=client.post('/api/lead-management/cases',json=payload)
                assert created.status_code==201,created.text
                record=created.json()['case'];url='/api/lead-management/cases/'+record['number']
                assert delivery.call_count==1
                detail=client.get(url)
                assert detail.status_code==200,detail.text
                assert detail.json()['case']['displayStatus']=='New'
                assert detail.json()==client.get('/api/lead-management/cases/'+record['id']).json()
                assert client.get('/api/lead-management/cases?q=Fixture&category=billing&assigneeId='+current.user_id).json()['cases'][0]['id']==record['id']
                assert client.get('/api/lead-management/cases?priority=4').json()['cases']==[]
                invalid=client.patch(url,json={'subject':'Should roll back','assigneeId':users[1].user_id})
                assert invalid.status_code==404 and client.get(url).json()['case']['subject']=='Fixture case'
                edited=client.patch(url,json={'status':'pending','pendingWith':'learner','dueAt':'2026-10-15T10:00:00Z','preventable':False,'rootCause':'Fixture','source':'auto','priority':1,'escalate':True})
                assert edited.status_code==200,edited.text
                detail=client.get(url).json()
                assert detail['case']['displayStatus']=='Pending Learner' and detail['case']['slaState']=='paused'
                assert detail['case']['priority']==1 and detail['case']['isAuto'] is True
                assert client.post(url+'/comments',json={'text':'First response'}).status_code==201
                first_response=client.get(url).json()['case']['firstResponseAt']
                assert first_response is not None
                assert client.post(url+'/comments',json={'text':'Second response'}).status_code==201
                assert client.get(url).json()['case']['firstResponseAt']==first_response
                count=len(client.get(url).json()['timeline'])
                assert client.patch(url,json={'priority':1}).status_code==200
                assert len(client.get(url).json()['timeline'])==count
                assert client.patch(url,json={'status':'closed'}).status_code==400
                assert client.post(url+'/close',json={'resolution':' '}).status_code==422
                closed=client.post(url+'/close',json={'resolution':'Fixture resolved','resolutionCode':'fixed'})
                assert closed.status_code==200,closed.text
                assert delivery.call_count==2
                assert client.post(url+'/close',json={'resolution':'Again'}).status_code==409 and delivery.call_count==2
                assert client.get(url).json()['nba'] is None
                assert client.post(url+'/reopen').status_code==200
                assert client.post(url+'/reopen').status_code==409
                detail=client.get(url).json()
                assert detail['case']['displayStatus']=='Reopened' and detail['case']['reopenCount']==1
                assert detail['case']['resolution']=='Fixture resolved' and detail['case']['closedAt'] is None
                dashboard=client.get('/api/lead-management/cases/dashboard')
                assert dashboard.status_code==200,dashboard.text
                assert dashboard.json()['counts']['total']==1 and dashboard.json()['counts']['inProgress']==1
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM slack_delivery_log'))==2
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='case_closed'"))==1
                    assert session.scalar(text('SELECT created_by_id FROM support_case WHERE work_item_id=:id'),dict(id=record['id']))==actor
                    assert session.scalar(text("SELECT state FROM work_item WHERE id=:id"),dict(id=record['id']))=='in_progress'
                # Notification outage must not roll back the case close.
                delivery.return_value={'httpStatus':0,'ok':False,'response':'Fixture timeout'}
                assert client.post(url+'/close',json={'resolution':'Still saved'}).status_code==200
                assert client.get(url).json()['case']['status']=='closed'
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM slack_delivery_log WHERE status='error'"))==1
                lead_payload=dict(name='Lead fixture',email='lead@example.test',phone='9876543210',phoneCountryCode='+91',value='12345.67',leadStatus='Interested in demo',deliveryMode='offline',nextFollowupAt='2026-10-20',stage='new')
                lead_response=client.post('/api/lead-management/leads',json=lead_payload)
                assert lead_response.status_code==201,lead_response.text
                lead_id=lead_response.json()['lead']['id']
                with fixture_session(tenant_a) as session:
                    lead=session.execute(text('SELECT * FROM lead WHERE work_item_id=:id'),dict(id=lead_id)).mappings().one()
                    lead_party=session.scalar(text('SELECT party_id FROM work_item WHERE id=:id'),dict(id=lead_id))
                    assert lead['value']=='12345.67' and lead['heat']=='warm' and lead['score']==50
                    assert lead['lead_status']=='interested_in_demo' and lead['delivery_mode']=='classroom'
                    assert lead['advisor_id']==actor
                    assert session.scalar(text("SELECT value FROM contact_point WHERE party_id=:party AND kind='phone'"),dict(party=lead_party))=='+919876543210'
                    assert session.scalar(text("SELECT count(*) FROM party_consent WHERE party_id=:party AND opt_in AND source='auto_on_lead_create'"),dict(party=lead_party))==3
                    timeline=session.execute(text('SELECT verb,detail FROM activity WHERE work_item_id=:id'),dict(id=lead_id)).mappings().all()
                    assert len(timeline)==1 and timeline[0]['verb']=='Lead created'
                    assert 'sent' not in timeline[0]['detail'] and 'payment' not in timeline[0]['detail']
                    count=session.scalar(text('SELECT count(*) FROM party'))
                assert client.post('/api/lead-management/leads',json={**lead_payload,'advisorId':users[1].user_id}).status_code==404
                assert client.post('/api/lead-management/leads',json={**lead_payload,'programId':str(uuid4())}).status_code==404
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM party'))==count
                lead_url='/api/lead-management/leads/'+lead_response.json()['lead']['number']
                config_url='/api/lead-management/integrations/interakt'
                assert client.post(lead_url+'/sync-interakt').status_code==400
                assert client.put(config_url,json={'apiKey':'fixture-interakt-key','enabled':True}).status_code==200
                configuration=client.get(config_url).json()
                assert configuration['configured'] and configuration['enabled'] and configuration['keyMasked']!='fixture-interakt-key'
                synced=client.post(lead_url+'/sync-interakt')
                assert synced.status_code==200 and synced.json()['outcome']['status']=='synced',synced.text
                assert client.get(config_url).json()['lastSyncAt'] is not None
                missing_phone=client.post('/api/lead-management/leads',json={'name':'No phone'}).json()['lead']
                bulk_sync=client.post('/api/lead-management/leads/sync-interakt',json={'ids':[lead_id,missing_phone['number'],'LEAD-NOT-FOUND']})
                assert bulk_sync.status_code==200,bulk_sync.text
                assert bulk_sync.json()['synced']==1 and bulk_sync.json()['skipped']==1
                sync.side_effect=lambda key,lead:dict(status='failed',number=lead['number'],error='Fixture provider failure')
                assert client.post(lead_url+'/sync-interakt').status_code==502
                assert client.put(config_url,json={'enabled':False}).status_code==200
                assert client.get(config_url).json()['configured'] is True
                assert client.post(lead_url+'/sync-interakt').status_code==400
                assert client.put(config_url,json={'enabled':True}).status_code==200
                current=users[1]
                assert client.get(config_url).json()['configured'] is False
                assert client.put(config_url,json={'apiKey':'fixture-other-key'}).status_code==200
                assert client.post(lead_url+'/sync-interakt').status_code==404
                assert client.delete(lead_url+'/purge').status_code==404
                current=users[0]
                assert client.delete(lead_url+'/purge').status_code==409
                assert client.delete(lead_url).status_code==200
                # A real NO ACTION foreign key must roll the entire purge back.
                linked_case=client.post('/api/lead-management/cases',json={**payload,'partyId':str(lead_party)}).json()['case']
                refused=client.delete(lead_url+'/purge')
                assert refused.status_code==409,refused.text
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM lead WHERE work_item_id=:id'),dict(id=lead_id))==1
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='lead_purged' AND target_id=:id"),dict(id=lead_id))==0
                    session.execute(text('UPDATE support_case SET party_id=NULL WHERE work_item_id=:id'),dict(id=linked_case['id']))
                    session.execute(text('UPDATE work_item SET party_id=NULL WHERE id=:id'),dict(id=linked_case['id']))
                purged=client.delete(lead_url+'/purge')
                assert purged.status_code==200,purged.text
                assert client.delete(lead_url+'/purge').status_code==404
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM party WHERE id=:id'),dict(id=lead_party))==0
                    assert session.scalar(text('SELECT count(*) FROM contact_point WHERE party_id=:id'),dict(id=lead_party))==0
                    assert session.scalar(text('SELECT count(*) FROM party_consent WHERE party_id=:id'),dict(id=lead_party))==0
                    assert session.scalar(text('SELECT count(*) FROM activity WHERE work_item_id=:id'),dict(id=lead_id))==0
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='lead_purged' AND target_id=:id"),dict(id=lead_id))==1
                    protected_party=session.scalar(text('SELECT party_id FROM work_item WHERE id=:id'),dict(id=missing_phone['id']))
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'learner')"),dict(tenant=tenant_a,party=protected_party))
                assert client.delete('/api/lead-management/leads/'+missing_phone['id']+'/purge').status_code==409
                print('Interakt: partial config, secret masking, tenant isolation, single/bulk success, missing-phone skip and provider failure passed with mocked delivery')
                print('Purge: active/learner guards, foreign-key rollback, audit preservation, contact/consent cascades and repeat deletion passed on TEMP records')
                print('Lead creation: atomic contact/role records, canonical phone, exact quote, default advisor, legacy consent bootstrap, truthful history and foreign-reference rollback passed')
                current=users[1]
                assert client.get('/api/lead-management/cases').json()['cases']==[]
                assert client.get('/api/lead-management/cases/dashboard').json()['counts']['total']==0
                for method,suffix,body in [('GET','',None),('PATCH','',{'subject':'Forbidden'}),('POST','/comments',{'text':'Forbidden'}),('POST','/close',{'resolution':'Forbidden'}),('POST','/reopen',None)]:
                    assert client.request(method,url+suffix,json=body).status_code==404
                assert client.post('/api/lead-management/cases',json={**payload,'partyId':str(actor)}).status_code==404
                print('Cases: filters, dashboard/detail, actor attribution, atomic edits, comments, first response, close/reopen, preserved resolution, duplicate guard and tenant isolation passed')
                print('Slack: existing event rules, mocked delivery, independent logs and notification-failure preservation passed')
        finally:transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All TEMP changes rolled back; no notifications sent or production sequences advanced.')
