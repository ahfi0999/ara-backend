"""Restricted-role PostgreSQL checks using only temporary tables and rollback."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.main import app
from app.auth import authenticate,Principal
from app.lead_management import database,identity,people,catalog,programs,cohorts,views,summary,workspace,notes,consent,lead_lifecycle,lead_edit,records,tasks,batch_sessions,events,approvals,learner_reads,learner_assignments,learner_fees,enrollments,convert,batch_board,cases,notifications

tenant_a,tenant_b=str(uuid4()),str(uuid4())
subject='fixture-admin'


@contextmanager
def fixture_session(tenant):
    with Session(connection,expire_on_commit=False,join_transaction_mode='create_savepoint') as session,session.begin():
        session.execute(text("SELECT set_config('app.tenant_id',:tenant,true)"),{'tenant':tenant})
        yield session


def profile(path,params):
    sub=path.removeprefix('users/')
    return dict(user_id=sub,email=sub+'@example.test',email_verified=True,name='Fixture '+sub)


try:
    # Verify the real pool does not retain its transaction-scoped tenant setting.
    with database.tenant_session(tenant_a) as session:
        assert session.scalar(text("SELECT current_setting('app.tenant_id')"))==tenant_a
    with database.engine().connect() as connection:
        assert connection.scalar(text("SELECT nullif(current_setting('app.tenant_id',true),'')")) is None
    with database.engine().connect() as connection:
        transaction=connection.begin()
        try:
            for table in ('app_user','party','contact_point','lead','user_view_preference','saved_view','stack','course','program','program_course','cohort','batch_assignment','enrolment','work_item','party_role','approval','agent_run','deal','support_case','activity','message_template','leave_day','party_consent','audit_log','campaign','campaign_trigger','campaign_trigger_fire','campaign_recipient','lead_score_signal','agent_assignment','agent','lead_task','calendar_event','course_assignment','learner_profile','batch_session','attendance','slack_rule','slack_delivery_log'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
                # Same effective policy as the configured CRM database.
                connection.exec_driver_sql(f'''CREATE POLICY fixture_tenant ON "{table}" USING (tenant_id=current_tenant() OR current_tenant() IS NULL) WITH CHECK (tenant_id=current_tenant() OR current_tenant() IS NULL)''')
            connection.exec_driver_sql('CREATE TEMP TABLE calendar_invitee (LIKE public.calendar_invitee INCLUDING DEFAULTS INCLUDING INDEXES INCLUDING CONSTRAINTS) ON COMMIT DROP')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp,public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE fixture_audit_id')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_enrolment')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE seq_support_case')
            connection.exec_driver_sql("ALTER TABLE pg_temp.audit_log ALTER COLUMN id SET DEFAULT nextval('pg_temp.fixture_audit_id')")
            app.dependency_overrides[authenticate]=lambda:Principal(subject=subject,permissions=frozenset(['admin:dashboards']))
            with ExitStack() as stack:
                for module in (identity,people,catalog,programs,cohorts,views,summary,workspace,notes,consent,lead_lifecycle,lead_edit,records,tasks,batch_sessions,events,approvals,learner_reads,learner_assignments,learner_fees,enrollments,convert,batch_board,cases,notifications):stack.enter_context(patch.object(module,'tenant_session',fixture_session))
                tenant=stack.enter_context(patch.object(identity,'default_tenant',return_value=tenant_a))
                directory=stack.enter_context(patch.object(identity,'management_get',side_effect=profile))
                delivery=stack.enter_context(patch.object(notifications,'post_to_slack',return_value={'httpStatus':200,'ok':True,'response':'ok'}))
                client=stack.enter_context(TestClient(app))
                first=client.get('/api/lead-management/identity')
                assert first.status_code==200,first.text
                user_a=first.json()['userId']
                assert first.json()['tenantId']==tenant_a
                assert client.get('/api/lead-management/identity').json()['userId']==user_a
                assert directory.call_count==1
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM app_user'))==1
                    assert session.scalar(text('SELECT count(*) FROM party'))==1
                    assert session.scalar(text('SELECT count(*) FROM contact_point'))==1
                tenant.return_value=tenant_b
                # Existing subject cannot silently pull its tenant-A identity into B.
                # The source database has a global auth0_sub index: seed a different subject in B.
                subject='fixture-other'
                other=client.get('/api/lead-management/identity')
                assert other.status_code==200,other.text
                user_b=other.json()['userId']
                assert user_b!=user_a
                assert [r['id'] for r in client.get('/api/lead-management/users').json()['users']]==[user_b]
                tenant.return_value=tenant_a
                subject='fixture-admin'
                assert [r['id'] for r in client.get('/api/lead-management/users').json()['users']]==[user_a]
                assert client.patch('/api/lead-management/advisors/'+user_b,json={'name':'Forbidden'}).status_code==404
                print('Shared identity is idempotent; pooled tenant setting clears; users and advisor writes stay tenant-scoped: passed')
                payload={'name':'New Advisor','email':'advisor@example.test','role':'advisor'}
                created=client.post('/api/lead-management/advisors',json=payload)
                assert created.status_code==201,created.text
                advisor=created.json()['advisor']
                assert client.post('/api/lead-management/advisors',json={**payload,'email':'ADVISOR@example.test'}).status_code==409
                assert client.patch('/api/lead-management/advisors/'+advisor['id'],json={'name':'Renamed'}).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT name FROM party WHERE id=:id'),{'id':advisor['partyId']})=='Renamed'
                # Verified email can adopt a manually created advisor, preserving its identity/role.
                subject='fixture-adopt'
                directory.side_effect=lambda path,params:dict(user_id=subject,email='advisor@example.test',email_verified=True,name='Verified')
                adopted=client.get('/api/lead-management/identity')
                assert adopted.status_code==200,adopted.text
                assert adopted.json()['userId']==advisor['id'] and adopted.json()['user']['role']=='advisor'
                subject='fixture-admin'
                assert client.patch('/api/lead-management/advisors/'+advisor['id'],json={'active':False}).status_code==200
                subject='fixture-adopt'
                assert client.get('/api/lead-management/identity').status_code==403
                # Unverified email must never adopt a pre-existing advisor.
                subject='fixture-unverified'
                directory.side_effect=lambda path,params:dict(user_id=subject,email='advisor@example.test',email_verified=False)
                unverified=client.get('/api/lead-management/identity')
                assert unverified.status_code==200,unverified.text
                assert unverified.json()['userId']!=advisor['id'] and unverified.json()['user']['email'].endswith('@auth0.local')
                print('Advisor atomic creation, case-insensitive duplicate rejection, name mirroring, verified-email adoption and inactive/unverified identity handling: passed')
                subject='fixture-admin'
                prefs={'scope':'pipeline_list','preferences':[{'viewId':None,'hidden':True,'sortOrder':3}]}
                private_view=client.post('/api/lead-management/views',json={'name':'Mine','scope':'pipeline_list','filter':{'rules':[]},'columns':['name','status']})
                assert private_view.status_code==201,private_view.text
                view_id=private_view.json()['view']['id']
                assert private_view.json()['view']['ownerId']==user_a
                shared=client.post('/api/lead-management/views',json={'name':'Shared','scope':'pipeline_list','visibility':'shared'}).json()['view']['id']
                subject='fixture-second-admin'
                directory.side_effect=profile
                assert client.get('/api/lead-management/identity').status_code==200
                listed=client.get('/api/lead-management/views?scope=pipeline_list').json()['views']
                assert [v['id'] for v in listed]==[shared]
                assert client.patch('/api/lead-management/views/'+view_id,json={'name':'Stolen'}).status_code==403
                assert client.delete('/api/lead-management/views/'+view_id).status_code==403
                assert client.patch('/api/lead-management/views/'+shared,json={'name':'Team'}).status_code==200
                subject='fixture-admin'
                assert client.patch('/api/lead-management/views/'+view_id,json={'visibility':'shared'}).json()['noop']
                assert client.patch('/api/lead-management/views/'+view_id,json={'columns':[]}).json()['view']['columns'] is None
                assert client.delete('/api/lead-management/views/'+view_id).status_code==200
                totals=client.get('/api/lead-management/summary')
                assert totals.status_code==200,totals.text
                assert totals.json()['overall']['total']==0 and totals.json()['cases']['open']==0
                print('Personal/shared view visibility, owner-only edits, locked visibility and dashboard summary contract: passed')
                assert client.patch('/api/lead-management/me/view-preferences',json=prefs).status_code==200
                assert client.patch('/api/lead-management/me/view-preferences',json={'scope':'pipeline_list','preferences':[{'viewId':None,'sortOrder':8}]}).status_code==200
                rows=client.get('/api/lead-management/me/view-preferences?scope=pipeline_list').json()['preferences']
                assert len(rows)==1 and rows[0]['hidden'] and rows[0]['sortOrder']==8
                assert client.patch('/api/lead-management/me/view-preferences',json={'scope':'pipeline_list','preferences':[{'viewId':str(uuid4()),'hidden':True}]}).status_code==404
                stack_response=client.post('/api/lead-management/stacks',json={'name':'Technology'})
                assert stack_response.status_code==201,stack_response.text
                stack_id=stack_response.json()['stack']['id']
                assert client.post('/api/lead-management/stacks',json={'name':'TECHNOLOGY'}).status_code==409
                course_response=client.post('/api/lead-management/courses',json={'name':'Python'})
                assert course_response.status_code==201,course_response.text
                course_id=course_response.json()['course']['id']
                course2=client.post('/api/lead-management/courses',json={'name':'SQL'}).json()['course']['id']
                create={'name':'Engineering','stackId':stack_id,'price':'12500.50','durationValue':12,'durationUnit':'weeks','courseIds':[course_id]}
                created_program=client.post('/api/lead-management/programs',json=create)
                assert created_program.status_code==201,created_program.text
                program=created_program.json()['program']
                assert program['price']=='12500.50' and program['courseCount']==1
                program_path='/api/lead-management/programs/'+program['id']
                response=client.patch(program_path,json={'courseIds':[course2,course_id]})
                assert response.status_code==200,response.text
                assert [c['id'] for c in response.json()['program']['courses']]==[course_id,course2]
                assert client.patch(program_path,json={'name':'Must rollback','courseIds':[str(uuid4())]}).status_code==404
                listed=client.get('/api/lead-management/programs').json()['programs']
                assert listed[0]['name']=='Engineering'
                assert client.patch(program_path,json={'durationValue':None}).status_code==422
                assert client.patch(program_path,json={'courseIds':[]}).json()['program']['courseCount']==0
                assert client.patch('/api/lead-management/courses/'+course_id,json={'enabled':False}).status_code==200
                options=client.get('/api/lead-management/catalog').json()
                assert course_id not in [c['id'] for c in options['courses']]
                assert options['programs'][0]['price']=='12500.50'
                cohort=client.post('/api/lead-management/cohorts',json={'name':'Morning','courseId':course2,'trainerId':user_a,'daysOfWeek':['fri','mon'],'startTime':'09:00','endTime':'10:00','seats':10})
                assert cohort.status_code==201,cohort.text
                batch=cohort.json()['cohort']
                assert batch['schedule']=='Mon · Fri' and batch['timeLabel']=='09:00 – 10:00'
                batch_path='/api/lead-management/cohorts/'+batch['id']
                assert client.patch(batch_path,json={'courseId':course2,'trainerId':batch['trainerId'],'endTime':'10:30'}).status_code==200
                assert client.patch(batch_path,json={'startTime':'11:00'}).status_code==422
                assert client.patch(batch_path,json={'coTrainerId':user_a}).status_code==422
                assert client.patch(batch_path,json={'trainerId':user_b}).status_code==404
                assert client.patch(batch_path,json={'seats':-1}).status_code==422
                assert client.get('/api/lead-management/cohorts').json()['cohorts'][0]['timeLabel']=='09:00 – 10:30'
                print('Cohort cadence, partial time edits, trainer round trip, validation rollback and foreign trainer rejection: passed')
                template=client.post('/api/lead-management/message-templates',json={'title':'Fixture','body':'Saved text'})
                assert template.status_code==201,template.text
                template_id=template.json()['template']['id']
                assert client.patch('/api/lead-management/message-templates/'+template_id,json={'title':'Edited','body':'Updated text'}).status_code==200
                assert len(client.get('/api/lead-management/message-templates').json()['templates'])==1
                leave=client.post('/api/lead-management/leaves',json={'date':'2026-10-12','kind':'vacation'})
                assert leave.status_code==201,leave.text
                leave_id=leave.json()['leave']['id']
                assert client.post('/api/lead-management/leaves',json={'date':'2026-10-12','kind':'personal'}).json()['leave']['id']==leave_id
                assert client.patch('/api/lead-management/leaves/'+leave_id,json={'halfDay':'am'}).status_code==200
                assert len(client.get('/api/lead-management/leaves?from=2026-10-01&to=2026-10-31').json()['leaves'])==1
                subject='fixture-second-admin'
                assert client.patch('/api/lead-management/leaves/'+leave_id,json={'kind':'sick'}).status_code==403
                assert client.delete('/api/lead-management/leaves/'+leave_id).status_code==404
                subject='fixture-admin'
                assert client.delete('/api/lead-management/leaves/'+leave_id).status_code==200
                assert client.get('/api/lead-management/activity').json()=={'feed':[]}
                assert client.get('/api/lead-management/groups').json()['catalog']==identity.PERMISSIONS
                print('Saved message CRUD, leave upsert and owner-only mutation, activity feed and existing permission catalog: passed')
                with fixture_session(tenant_a) as session:
                    party_id=session.scalar(text('SELECT party_id FROM app_user WHERE id=:id'),{'id':user_a})
                    lead_id=str(uuid4());other_lead=str(uuid4())
                    for lead_ref,number in [(lead_id,'L-FIXTURE-1'),(other_lead,'L-FIXTURE-2')]:
                        session.execute(text("INSERT INTO work_item(id,tenant_id,number,type,party_id) VALUES (:id,:tenant,:number,'lead',:party)"),dict(id=lead_ref,tenant=tenant_a,number=number,party=party_id))
                note=client.post('/api/lead-management/leads/L-FIXTURE-1/notes',json={'text':'Original note'})
                assert note.status_code==201,note.text
                note_id=note.json()['id']
                endpoint='/api/lead-management/leads/'+lead_id+'/notes/'+note_id
                assert client.patch('/api/lead-management/leads/'+other_lead+'/notes/'+note_id,json={'text':'Wrong lead'}).status_code==404
                with fixture_session(tenant_a) as session:
                    original_ts=session.scalar(text('SELECT ts FROM activity WHERE id=:id'),{'id':note_id})
                assert client.patch(endpoint,json={'text':'Edited note'}).status_code==200
                assert client.patch(endpoint,json={'text':'Edited again'}).status_code==200
                assert client.patch(endpoint,json={'text':'Edited again'}).status_code==200
                with fixture_session(tenant_a) as session:
                    row=session.execute(text('SELECT detail,payload,ts FROM activity WHERE id=:id'),{'id':note_id}).mappings().one()
                    assert row['detail']=='Edited again' and row['ts']==original_ts
                    assert [edit['previous'] for edit in row['payload']['edits']]==['Original note','Edited note']
                    assert all(edit['byUserId']==user_a for edit in row['payload']['edits'])
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE verb='Note edited'"))==2
                    audit_id=str(session.scalar(text("SELECT id FROM activity WHERE verb='Note edited' LIMIT 1")))
                assert client.patch('/api/lead-management/leads/'+lead_id+'/notes/'+audit_id,json={'text':'Overwrite audit'}).status_code==400
                assert client.post('/api/lead-management/leads/'+lead_id+'/notes',json={'text':'   '}).status_code==422
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.patch(endpoint,json={'text':'Cross tenant'}).status_code==404
                assert client.post('/api/lead-management/leads/'+lead_id+'/notes',json={'text':'Cross tenant'}).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                comms='/api/lead-management/leads/'+lead_id+'/comms'
                assert client.post(comms,json={'kind':'email','body':'Recorded communication','subject':'Fixture'}).status_code==201
                assert client.post(comms,json={'kind':'schedule','when':'2026-10-12T10:00:00Z'}).status_code==201
                assert client.post(comms,json={'kind':'schedule','when':'not a date'}).status_code==422
                endpoint_consent='/api/lead-management/party/'+str(party_id)+'/consent'
                assert client.put(endpoint_consent+'/email',json={'optIn':True,'source':'explicit_fixture','evidenceUrl':'https://example.test/proof'}).status_code==200
                assert client.put(endpoint_consent+'/email',json={'optIn':False,'source':'fixture_withdrawal'}).status_code==200
                history=client.get(endpoint_consent).json()['consent']
                assert len(history)==2 and len([row for row in history if row['validTo'] is None])==1
                assert [row for row in history if row['validTo'] is None][0]['optIn'] is False
                assert client.put(endpoint_consent+'/email',json={'optIn':'true','source':'invalid'}).status_code==422
                assert client.put('/api/lead-management/party/'+str(uuid4())+'/consent/email',json={'optIn':True,'source':'missing'}).status_code==404
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE verb IN ('Consent granted','Consent withdrawn')"))==2
                # Failure to attribute the audit must also roll back the consent change.
                with patch.object(consent,'user_party',side_effect=RuntimeError('fixture audit failure')):
                    with TestClient(app,raise_server_exceptions=False) as failed_client:
                        assert failed_client.put(endpoint_consent+'/email',json={'optIn':True,'source':'must_rollback'}).status_code==500
                assert len(client.get(endpoint_consent).json()['consent'])==2
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get(endpoint_consent).json()['consent']==[]
                assert client.put(endpoint_consent+'/email',json={'optIn':True,'source':'foreign'}).status_code==404
                assert client.post(comms,json={'kind':'email','body':'Foreign'}).status_code==404
                print('Communication logs and explicit consent: validation, historical withdrawal, atomic audit rollback and tenant isolation passed')
                tenant.return_value=tenant_a
                subject='fixture-admin'
                with fixture_session(tenant_a) as session:
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"),dict(tenant=tenant_a,party=party_id))
                    session.execute(text('INSERT INTO lead(tenant_id,work_item_id) VALUES (:tenant,:work)'),dict(tenant=tenant_a,work=lead_id))
                lifecycle='/api/lead-management/leads/'+lead_id
                assert client.delete(lifecycle).status_code==200
                trash=client.get('/api/lead-management/leads/deleted').json()['leads']
                assert [row['id'] for row in trash]==[lead_id]
                assert client.delete(lifecycle).status_code==409
                assert client.post(lifecycle+'/restore').status_code==200
                assert client.get('/api/lead-management/leads/deleted').json()['leads']==[]
                assert client.post(lifecycle+'/restore').status_code==409
                assert client.post('/api/lead-management/leads/'+str(uuid4())+'/restore').status_code==404
                with fixture_session(tenant_a) as session:
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'learner')"),dict(tenant=tenant_a,party=party_id))
                assert client.delete(lifecycle).status_code==409
                with fixture_session(tenant_a) as session:
                    session.execute(text("DELETE FROM party_role WHERE party_id=:party AND role='learner'"),dict(party=party_id))
                # Simulate a statement failure after role update: nested savepoint must restore it.
                from sqlalchemy.exc import SQLAlchemyError
                original_activity=lead_lifecycle.activity
                call_count=[0]
                def fail_once(*args,**kwargs):
                    call_count[0]+=1
                    if call_count[0]==1:args[0].execute(text("SELECT CAST('fixture_invalid_integer' AS integer)"))
                    return original_activity(*args,**kwargs)
                with patch.object(lead_lifecycle,'activity',side_effect=fail_once):
                    bulk=client.post('/api/lead-management/leads/bulk-delete',json={'ids':[lead_id,lead_id,str(uuid4())]})
                assert bulk.status_code==200,bulk.text
                assert bulk.json()['deleted']==1 and len(bulk.json()['failed'])==2
                assert client.post(lifecycle+'/restore').status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='lead_deleted'"))==2
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='lead_restored'"))==2
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.delete(lifecycle).status_code==404
                assert client.post(lifecycle+'/restore').status_code==404
                assert client.get('/api/lead-management/leads/deleted').json()['leads']==[]
                tenant.return_value=tenant_a
                subject='fixture-admin'
                with fixture_session(tenant_a) as session:
                    trigger_id=str(uuid4())
                    session.execute(text("INSERT INTO campaign_trigger(id,tenant_id,name,content_sid,event_type,condition,enabled) VALUES (:id,:tenant,'Fixture trigger','HXfixture','lead.rating_changed',CAST(:condition AS jsonb),true)"),dict(id=trigger_id,tenant=tenant_a,condition='{"to":"hot"}'))
                patch_body={'name':'Lead Edited','email':'lead@example.test','phone':'919876543210','phoneCountryCode':'+91','city':'Hyderabad','score':80,'rating':'hot','stage':'demo','programId':program['id'],'advisorId':user_a,'value':'149000','feePaid':'123.45','nextFollowupAt':'2026-10-12','deliveryMode':'offline','leadStatus':'Demo Attended'}
                edited=client.patch(lifecycle,json=patch_body)
                assert edited.status_code==200,edited.text
                assert edited.json()['lead']['heat']=='hot' and edited.json()['lead']['stageLabel']=='Demo / Trial'
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT value FROM contact_point WHERE party_id=:party AND kind='phone' AND is_primary"),dict(party=party_id))=='+919876543210'
                    assert str(session.scalar(text('SELECT fee_paid FROM lead WHERE work_item_id=:id'),dict(id=lead_id)))=='123.45'
                    assert session.scalar(text('SELECT delivery_mode FROM lead WHERE work_item_id=:id'),dict(id=lead_id))=='classroom'
                    assert session.scalar(text('SELECT count(*) FROM campaign_recipient'))==1
                    assert session.scalar(text('SELECT count(*) FROM campaign_trigger_fire'))==1
                    before_count=session.scalar(text("SELECT count(*) FROM activity WHERE verb='Edit'"))
                assert client.patch(lifecycle,json=patch_body).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE verb='Edit'"))==before_count
                assert client.patch(lifecycle,json={'rating':'warm'}).status_code==200
                assert client.patch(lifecycle,json={'rating':'hot'}).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM campaign_trigger_fire'))==1
                assert client.patch(lifecycle,json={'name':'Must not persist','value':'wrong'}).status_code==422
                assert client.patch(lifecycle,json={'name':'Must not persist','advisorId':user_b}).status_code==404
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT name FROM party WHERE id=:id'),dict(id=party_id))=='Lead Edited'
                assert client.patch(lifecycle,json={'programId':None,'email':None,'phone':None}).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT program FROM lead WHERE work_item_id=:id'),dict(id=lead_id)) is None
                    assert session.scalar(text("SELECT count(*) FROM contact_point WHERE party_id=:party AND kind IN ('email','phone') AND is_primary"),dict(party=party_id))==0
                def trigger_failure(session,*args,**kwargs):
                    session.execute(text("SELECT CAST('fixture_trigger_failure' AS integer)"))
                with patch.object(lead_edit,'evaluate_triggers',side_effect=trigger_failure):
                    assert client.patch(lifecycle,json={'stage':'neg'}).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT stage FROM lead WHERE work_item_id=:id'),dict(id=lead_id))=='neg'
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.patch(lifecycle,json={'name':'Foreign'}).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                bulk_edit=client.post('/api/lead-management/leads/bulk',json={'ids':[str(uuid4()),lead_id],'patch':{'source':'referral','rating':'warm'}})
                assert bulk_edit.status_code==200,bulk_edit.text
                assert bulk_edit.json()['updated']==1 and len(bulk_edit.json()['failed'])==1
                assert client.post('/api/lead-management/leads/bulk',json={'ids':[lead_id],'patch':{'name':'unsupported'}}).status_code==422
                assert client.post('/api/lead-management/leads/bulk',json={'ids':[lead_id],'patch':{}}).status_code==422
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT source_label FROM lead WHERE work_item_id=:id'),dict(id=lead_id))=='Referral'
                    assert session.scalar(text('SELECT count(*) FROM campaign_trigger_fire'))==1
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.post('/api/lead-management/leads/bulk',json={'ids':[lead_id],'patch':{'rating':'cold'}}).json()['updated']==0
                tenant.return_value=tenant_a
                subject='fixture-admin'
                record=client.get('/api/lead-management/records/'+lead_id)
                assert record.status_code==200,record.text
                detail=record.json()
                assert detail['lead']['attributes']['feePaid']=='123.45'
                assert detail['lead']['attributes']['email'] is None
                assert detail['lead']['attributes']['signals']==[]
                assert detail['lead']['attributes']['agentsOnLead']==[]
                assert detail['approval'] is None and detail['isLearner'] is False and detail['enrollment'] is None
                assert any(row['id']==note_id for row in detail['timeline'])
                assert client.get('/api/lead-management/records/L-FIXTURE-1').json()==detail
                with fixture_session(tenant_a) as session:
                    case_id=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,'CASE-FIXTURE','support_case',:party) RETURNING id"),dict(tenant=tenant_a,party=party_id))
                    session.execute(text("INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,verb,tag) VALUES (:tenant,:work,:party,'user','Fixture case','you')"),dict(tenant=tenant_a,work=case_id,party=party_id))
                assert any(row['originNumber']=='CASE-FIXTURE' for row in client.get('/api/lead-management/records/'+lead_id).json()['timeline'])
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get('/api/lead-management/records/'+lead_id).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                new_task=client.post('/api/lead-management/tasks',json={'leadNumber':'L-FIXTURE-1','title':'Fixture follow-up','dueAt':'2026-10-12T23:59:00Z','durationMin':30})
                assert new_task.status_code==201,new_task.text
                task_id=new_task.json()['task']['id']
                task_url='/api/lead-management/tasks/'+task_id
                assert new_task.json()['task']['assigneeId']==user_a
                assert len(client.get('/api/lead-management/tasks?from=2026-10-12&to=2026-10-12').json()['tasks'])==1
                assert client.get('/api/lead-management/tasks?from=2026-10-13&to=2026-10-14').json()['tasks']==[]
                assert client.get('/api/lead-management/tasks?lead=missing').status_code==404
                assert client.get('/api/lead-management/tasks?assignee='+user_b).json()['tasks']==[]
                completed=client.patch(task_url,json={'status':'done'})
                assert completed.status_code==200 and completed.json()['task']['completedAt']
                assert client.patch(task_url,json={'status':'done'}).json()['task']['completedAt']==completed.json()['task']['completedAt']
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE payload->>'kind'='task_done'"))==1
                assert client.patch(task_url,json={'status':'open','assigneeId':None}).json()['task']['completedAt'] is None
                assert client.patch(task_url,json={'assigneeId':user_b}).status_code==404
                assert client.patch(task_url,json={'durationMin':0}).status_code==422
                assert client.patch(task_url,json={'dueAt':'2026-10-13T10:00:00Z','notes':None}).status_code==200
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get('/api/lead-management/tasks').json()['tasks']==[]
                assert client.patch(task_url,json={'status':'done'}).status_code==404
                assert client.delete(task_url).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                assert client.delete(task_url).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text("SELECT count(*) FROM activity WHERE payload->>'taskId'=:id"),dict(id=task_id))==2
                tenant.return_value=tenant_b
                subject='fixture-other'
                tenant.return_value=tenant_a
                subject='fixture-admin'
                sessions=client.get('/api/lead-management/batches/sessions?from=2026-10-01&to=2026-10-31')
                assert sessions.status_code==200,sessions.text
                assert sessions.json()['sessions'] and all(row['isTrainer'] for row in sessions.json()['sessions'])
                assert sessions.json()['sessions'][0]['startAt'].endswith('T03:30:00.000Z')
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get('/api/lead-management/batches/sessions?from=2026-10-01&to=2026-10-31').json()['sessions']==[]
                tenant.return_value=tenant_a
                subject='fixture-second-admin'
                second_id=client.get('/api/lead-management/identity').json()['userId']
                subject='fixture-admin'
                event=client.post('/api/lead-management/events',json={'title':'Fixture event','startAt':'2026-10-12T10:00:00Z','endAt':'2026-10-12T11:00:00Z','inviteeIds':[second_id,second_id,user_a]})
                assert event.status_code==201,event.text
                event_id=event.json()['id'];event_url='/api/lead-management/events/'+event_id
                details=client.get(event_url).json()
                assert len(details['invitees'])==2 and 'organizerPartyId' not in details['event']
                assert all('partyId' not in person for person in details['invitees'])
                assert len(client.get('/api/lead-management/events?from=2026-10-12&to=2026-10-12').json()['events'])==1
                assert client.patch(event_url,json={'startAt':'2026-10-12T12:00:00Z'}).status_code==422
                subject='fixture-second-admin'
                assert client.get(event_url).status_code==200
                assert client.patch(event_url,json={'title':'Not organizer'}).status_code==403
                assert client.delete(event_url).status_code==403
                assert client.post(event_url+'/invitees',json={'userIds':[]}).status_code==403
                assert client.post(event_url+'/respond',json={'rsvp':'tentative'}).status_code==200
                subject='fixture-unverified'
                assert client.get(event_url).status_code==404
                assert client.post(event_url+'/respond',json={'rsvp':'accepted'}).status_code==404
                subject='fixture-admin'
                assert client.post(event_url+'/invitees',json={'userIds':[user_b]}).status_code==404
                assert len(client.get(event_url).json()['invitees'])==2
                assert client.post(event_url+'/invitees',json={'userIds':[]}).status_code==200
                subject='fixture-second-admin'
                assert client.get(event_url).status_code==404
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get(event_url).status_code==404
                assert client.get('/api/lead-management/events').json()['events']==[]
                assert client.post(event_url+'/respond',json={'rsvp':'accepted'}).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                assert client.delete(event_url).status_code==200
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM calendar_invitee WHERE event_id=:id'),dict(id=event_id))==0
                tenant.return_value=tenant_b
                subject='fixture-other'
                tenant.return_value=tenant_a
                subject='fixture-admin'
                with fixture_session(tenant_a) as session:
                    approval_id=session.scalar(text("INSERT INTO approval(tenant_id,work_item_id,action_type,mode,status,proposed) VALUES (:tenant,:work,'send_email','supervised','pending','{}'::jsonb) RETURNING id"),dict(tenant=tenant_a,work=lead_id))
                approval_url='/api/lead-management/approvals/'+str(approval_id)+'/decide'
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.post(approval_url,json={'decision':'approve'}).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                approved=client.post(approval_url,json={'decision':'approve','proposed':{'body':'Edited draft'}})
                assert approved.status_code==200,approved.text
                assert approved.json()['status']=='approved'
                assert client.post(approval_url,json={'decision':'reject'}).status_code==409
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT proposed FROM approval WHERE id=:id'),dict(id=approval_id))=={'body':'Edited draft'}
                    event=session.execute(text("SELECT verb,detail,tag FROM activity WHERE payload->>'approvalId'=:id"),dict(id=str(approval_id))).mappings().one()
                    assert event['verb']=='Approved' and 'sent' not in event['detail'] and event['tag']=='you'
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='approval_approved'"))==1
                tenant.return_value=tenant_b
                subject='fixture-other'
                tenant.return_value=tenant_a
                subject='fixture-admin'
                learner_url='/api/lead-management/learners/'+str(party_id)
                with fixture_session(tenant_a) as session:
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'learner')"),dict(tenant=tenant_a,party=party_id))
                    enrolment_id=session.scalar(text("INSERT INTO enrolment(tenant_id,party_id,program_id,status) VALUES (:tenant,:party,:program,'active') RETURNING id"),dict(tenant=tenant_a,party=party_id,program=program['id']))
                assert client.get('/api/lead-management/learners/summary').json()['summary']['totalLearners']==1
                assert client.get('/api/lead-management/learners').json()['learners'][0]['status']=='Enrolled'
                assert client.post(learner_url+'/batches',json={'cohortId':batch['id']}).status_code==409
                assigned=client.post(learner_url+'/courses',json={'courseIds':[course2,course_id,str(uuid4())]})
                assert assigned.status_code==201,assigned.text
                assert assigned.json()['added']==1 and assigned.json()['skipped']==2
                course_assignment=assigned.json()['outcomes'][0]['courseAssignmentId']
                assert client.post(learner_url+'/courses',json={'courseId':course2}).status_code==409
                assert client.get('/api/lead-management/learners').json()['learners'][0]['status']=='Assigned'
                assigned_batch=client.post(learner_url+'/batches',json={'cohortId':batch['id']})
                assert assigned_batch.status_code==201,assigned_batch.text
                batch_assignment=assigned_batch.json()['assignmentId']
                assert client.get('/api/lead-management/learners').json()['learners'][0]['status']=='In batch'
                assert client.post(learner_url+'/batches',json={'cohortId':batch['id']}).status_code==409
                assert client.patch(learner_url+'/courses/'+course_assignment,json={'status':'completed'}).status_code==200
                assert client.patch(learner_url+'/batches/'+batch_assignment,json={'status':'deferred'}).status_code==200
                fee=client.patch(learner_url+'/fee',json={'feeQuoted':'12345.67','feePaid':'123.45','dueDate':'2026-10-15','paymentStatus':'pending','paymentProofs':['https://example.test/receipt'],'feeNotes':'Fixture'})
                assert fee.status_code==200,fee.text
                assert fee.json()['fee']['feeQuoted']=='12345.67' and fee.json()['fee']['feePaid']=='123.45'
                assert fee.json()['fee']['paymentProofUrl']=='https://example.test/receipt'
                assert client.patch(learner_url+'/fee',json={'feePaid':'-1'}).status_code==422
                assert client.patch(learner_url+'/fee',json={'paymentProofs':[]}).json()['fee']['paymentProofUrl'] is None
                assert client.get(learner_url).json()['party']['feePaid']=='123.45'
                assert client.patch(learner_url+'/batches/'+batch_assignment,json={'status':'active'}).status_code==200
                board_url='/api/lead-management/batches/'+batch['id']
                with fixture_session(tenant_a) as session:
                    session.execute(text("UPDATE cohort SET start_date='2026-10-05',end_date='2026-10-16' WHERE id=:id"),dict(id=batch['id']))
                materialized=client.post(board_url+'/sessions/materialize',json={'from':'2026-10-01','to':'2026-10-31'})
                assert materialized.status_code==200,materialized.text
                assert materialized.json()['created']==4
                assert client.post(board_url+'/sessions/materialize',json={}).json()['created']==0
                session_list=client.get(board_url+'/sessions')
                assert session_list.status_code==200,session_list.text
                assert len(session_list.json()['sessions'])==4
                session_id=session_list.json()['sessions'][0]['id']
                session_url='/api/lead-management/batches/sessions/'+session_id
                roster=client.get(session_url+'/attendance')
                assert roster.status_code==200,roster.text
                assert roster.json()['roster'][0]['partyId']==str(party_id)
                marked=client.put(session_url+'/attendance',json={'marks':[{'partyId':str(party_id),'status':'present'}]})
                assert marked.status_code==200,marked.text
                assert marked.json()['saved']==1
                assert client.put(session_url+'/attendance',json={'marks':[{'partyId':str(party_id),'status':'late'}]}).status_code==200
                assert client.put(session_url+'/attendance',json={'marks':[{'partyId':str(party_id),'status':'absent'},{'partyId':str(uuid4()),'status':'present'}]}).status_code==422
                assert client.get(session_url+'/attendance').json()['roster'][0]['status']=='late'
                edited=client.patch(session_url,json={'status':'delivered','recordingUrl':'https://example.test/recording','recordingPublishedAt':True,'notes':'Fixture'})
                assert edited.status_code==200,edited.text
                assert edited.json()['session']['recordingPublishedAt'] is not None
                detail_response=client.get(board_url+'/detail')
                assert detail_response.status_code==200,detail_response.text
                assert detail_response.json()['detail']['sessionsDelivered']==1 and detail_response.json()['detail']['attendancePct']==100
                assert client.patch(session_url,json={'recordingPublishedAt':False}).json()['session']['recordingPublishedAt'] is None
                board_response=client.get('/api/lead-management/batches/board')
                assert board_response.status_code==200,board_response.text
                assert board_response.json()['batches'][0]['activeCount']==1
                assert client.get('/api/lead-management/batches/summary').json()['summary']['totalBatches']==1
                calendar_response=client.get('/api/lead-management/batches/board-sessions?from=2026-10-01&to=2026-10-31')
                assert calendar_response.status_code==200,calendar_response.text
                assert len(calendar_response.json()['sessions'])==4
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM attendance WHERE batch_session_id=:id'),dict(id=session_id))==1
                    assert str(session.scalar(text('SELECT marked_by FROM attendance WHERE batch_session_id=:id'),dict(id=session_id)))==str(party_id)
                print('Batch board: bounded idempotent scheduling, roster validation, atomic attendance, recording timestamps and read rollups passed')
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get('/api/lead-management/batches/board').json()['batches']==[]
                assert client.get(board_url+'/detail').status_code==404
                assert client.post(board_url+'/sessions/materialize',json={}).status_code==404
                assert client.get(board_url+'/sessions').json()['sessions']==[]
                assert client.patch(session_url,json={'status':'cancelled'}).status_code==404
                assert client.get(session_url+'/attendance').status_code==404
                assert client.put(session_url+'/attendance',json={'marks':[]}).status_code==404
                assert client.get('/api/lead-management/learners').json()['learners']==[]
                assert client.get(learner_url).status_code==404
                assert client.patch(learner_url+'/fee',json={'feePaid':'0'}).status_code==404
                assert client.delete(learner_url+'/courses/'+course_assignment).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                removed=client.delete(learner_url+'/courses/'+course_assignment)
                assert removed.status_code==200 and removed.json()['removedBatches']==1
                assert client.get(learner_url).json()['assignments']==[]
                tenant.return_value=tenant_b
                subject='fixture-other'
                tenant.return_value=tenant_a
                subject='fixture-admin'
                with fixture_session(tenant_a) as session:
                    enrollee=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Enrollment fixture') RETURNING id"),dict(tenant=tenant_a))
                    session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'enrolled')"),dict(tenant=tenant_a,party=enrollee))
                    pending_id=session.scalar(text("INSERT INTO enrolment(tenant_id,party_id,program_id,status,number) VALUES (:tenant,:party,:program,'pending','ENR-FIXTURE') RETURNING id"),dict(tenant=tenant_a,party=enrollee,program=program['id']))
                enrollment_url='/api/lead-management/enrollments/ENR-FIXTURE'
                unverified=client.post(enrollment_url+'/convert')
                assert unverified.status_code==409 and unverified.json()['code']=='payment_unverified'
                updated_fee=client.patch(enrollment_url+'/fee',json={'feeQuoted':'1000.33','feePaid':'200.11','paymentProofs':['https://example.test/proof']})
                assert updated_fee.status_code==200,updated_fee.text
                detail=client.get(enrollment_url)
                assert detail.status_code==200,detail.text
                assert detail.json()['enrolment']['feeDue']=='800.22' and detail.json()['party']['role']=='enrolled'
                assert client.get('/api/lead-management/enrollments/'+str(pending_id)).json()==detail.json()
                assert len(client.get('/api/lead-management/enrollments').json()['enrollments'])==2
                summary_response=client.get('/api/lead-management/enrollments/summary')
                assert summary_response.status_code==200,summary_response.text
                assert summary_response.json()['summary']['contractedTotal']==13346.0
                assert client.post(enrollment_url+'/verify-payment').status_code==200
                converted=client.post(enrollment_url+'/convert')
                assert converted.status_code==200,converted.text
                assert converted.json()['partyId']==str(enrollee)
                assert client.post(enrollment_url+'/convert').status_code==409
                assert client.get(enrollment_url).json()['party']['role']=='learner'
                with fixture_session(tenant_a) as session:
                    assert session.scalar(text('SELECT count(*) FROM learner_profile WHERE party_id=:party'),dict(party=enrollee))==1
                    assert session.scalar(text("SELECT count(*) FROM audit_log WHERE action='enrolled_to_learner' AND target_id=:id"),dict(id=pending_id))==1
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.get('/api/lead-management/enrollments').json()['enrollments']==[]
                assert client.get(enrollment_url).status_code==404
                assert client.post(enrollment_url+'/verify-payment').status_code==404
                assert client.post(enrollment_url+'/convert').status_code==404
                assert client.patch(enrollment_url+'/fee',json={'feePaid':'0'}).status_code==404
                tenant.return_value=tenant_a
                subject='fixture-admin'
                conversion_leads=[]
                with fixture_session(tenant_a) as session:
                    for index in range(2):
                        person=session.scalar(text("INSERT INTO party(tenant_id,kind,name) VALUES (:tenant,'person','Conversion fixture') RETURNING id"),dict(tenant=tenant_a))
                        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"),dict(tenant=tenant_a,party=person))
                        work=session.scalar(text("INSERT INTO work_item(tenant_id,number,type,party_id) VALUES (:tenant,:number,'lead',:party) RETURNING id"),dict(tenant=tenant_a,number='LEAD-CONVERSION-'+str(index),party=person))
                        session.execute(text("INSERT INTO lead(tenant_id,work_item_id,program_id,value,fee_paid,payment_proof_url) VALUES (:tenant,:work,:program,'1000.33',200.11,'https://example.test/proof')"),dict(tenant=tenant_a,work=work,program=program['id']))
                        conversion_leads.append(str(work))
                enrolled=client.post('/api/lead-management/leads/'+conversion_leads[0]+'/enroll',json={})
                assert enrolled.status_code==200,enrolled.text
                converted_id=enrolled.json()['enrolmentId']
                assert client.get('/api/lead-management/enrollments/'+converted_id).json()['enrolment']['feeDue']=='800.22'
                assert client.get('/api/lead-management/enrollments/'+converted_id).json()['party']['role']=='enrolled'
                assert client.post('/api/lead-management/leads/'+conversion_leads[0]+'/enroll',json={}).status_code==409
                assert client.post('/api/lead-management/leads/'+conversion_leads[0]+'/convert',json={}).status_code==409
                assert client.post('/api/lead-management/enrollments/'+converted_id+'/convert').status_code==409
                direct=client.post('/api/lead-management/leads/'+conversion_leads[1]+'/convert',json={})
                assert direct.status_code==200,direct.text
                assert client.get('/api/lead-management/enrollments/'+direct.json()['enrolmentId']).json()['party']['role']=='learner'
                assert client.post('/api/lead-management/leads/'+conversion_leads[1]+'/convert',json={}).status_code==409
                tenant.return_value=tenant_b
                subject='fixture-other'
                assert client.post('/api/lead-management/leads/'+conversion_leads[0]+'/enroll',json={}).status_code==404
                assert client.post('/api/lead-management/leads/'+conversion_leads[1]+'/convert',json={}).status_code==404
                print('Lead enrollment transitions: ledger seeding, temporary number sequence, pending/direct states, duplicate prevention and tenant isolation passed')
                print('Enrollments: id/number read, exact balance/summary, fee receipts, payment verification gate, one-time learner conversion and tenant isolation passed')
                print('Learners: board/summary/detail, course prerequisite, mixed assignment outcomes, statuses, exact fee ledger, receipt mirror, cascading unassignment and tenant isolation passed')
                print('Approval decisions: draft persistence, single decision, truthful activity, audit attribution and tenant isolation passed')
                print('Calendar events: private visibility, organizer-only edits, valid time ranges, deduplicated invitees, RSVP, invalid-invite rollback and tenant isolation passed')
                print('Batch calendar: assigned trainer identity, IST conversion and tenant isolation passed')
                print('Calendar tasks: aliases, assignment, inclusive day window, completion idempotency, reopening, rescheduling, deletion history and tenant isolation passed')
                print('Lead record: detail fields, numeric wire types, UUID/number lookup, note and shared-party case timeline, tenant isolation passed')
                print('Bulk edits: partial failure, supported field validation, source label and tenant isolation passed')
                print('Lead edits: contacts, exact money, normalized values, audit no-op, invalid-write rollback, tenant references, trigger matching/cooldown and trigger-failure savepoint passed')
                print('Lead lifecycle: soft-delete, trash, restore, learner guard, atomic audit, per-item rollback and tenant isolation passed')
                print('Lead notes: UUID/number lookup, append-only edit attribution, stable timeline, no-op, cross-lead and cross-tenant denial passed')
                assert client.get('/api/lead-management/programs').json()['programs']==[]
                assert client.patch('/api/lead-management/courses/'+course2,json={'name':'Forbidden'}).status_code==404
                assert client.post('/api/lead-management/programs',json=create).status_code==404
                assert client.get('/api/lead-management/message-templates').json()['templates']==[]
                assert client.delete('/api/lead-management/message-templates/'+template_id).status_code==404
                print('Catalog, stacks/courses/programs CRUD, exact price, stable course order, atomic rollback, archive filtering and cross-tenant references: passed')
                app.dependency_overrides[authenticate]=lambda:Principal(subject='learner',permissions=frozenset(['read:my-training']))
                assert client.get('/api/lead-management/users').status_code==403
                print('View preference partial upsert, unknown-view rejection and non-admin access rejection: passed')
        finally:
            transaction.rollback()
finally:
    app.dependency_overrides.clear()
    database.close_engine()
print('All changes rolled back; no live CRM records or identity-provider writes.')
