"""Real PostgreSQL ORM checks using TEMP tables and rolled-back transactions.

Storage and sign-in are mocked. No live application rows or sequences are mutated.
"""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.main import app
from app.auth import authenticate, Principal
from app.orm import engine, close_engine
from app import program_writes, settings_api, enrollments, attachments, user_admin, email_admin, mail_api, crm, crm_views, crm_onboarding


@contextmanager
def fixture_session():
    with Session(connection, expire_on_commit=False, join_transaction_mode='create_savepoint') as session, session.begin():
        yield session


try:
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for table in ('TrainingProgram', 'AppSettings', 'User', 'Enrollment', 'AppEvent', 'Attachment', 'Topic', 'TrainingTask', 'TrainerProfile', 'EmailAccount', 'EmailLog', 'CRM', 'CRMActivity', 'TrainingBatch'):
                connection.exec_driver_sql(f'CREATE TEMP TABLE "{table}" (LIKE public."{table}" INCLUDING DEFAULTS INCLUDING INDEXES) ON COMMIT DROP')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE fixture_program_id START 1000')
            connection.exec_driver_sql('ALTER TABLE "TrainingProgram" ALTER COLUMN id SET DEFAULT nextval(\'fixture_program_id\')')
            connection.exec_driver_sql('SET LOCAL search_path TO pg_temp, public')
            connection.exec_driver_sql('CREATE TEMP SEQUENCE trainee_id_sequence')
            for table in ('Enrollment', 'AppEvent', 'Attachment', 'EmailAccount', 'EmailLog', 'CRM', 'CRMActivity'):
                sequence = 'fixture_' + table.lower() + '_id'
                connection.exec_driver_sql(f'CREATE TEMP SEQUENCE {sequence} START 1000')
                connection.exec_driver_sql(f'ALTER TABLE "{table}" ALTER COLUMN id SET DEFAULT nextval(\'{sequence}\')')
            connection.exec_driver_sql("INSERT INTO \"User\" (id,name,email) VALUES ('admin','Admin','admin@example.test')")
            app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
            with ExitStack() as stack:
                for module in (program_writes,settings_api,enrollments,attachments,user_admin,email_admin,mail_api,crm,crm_views,crm_onboarding):
                    stack.enter_context(patch.object(module,'unit_of_work',fixture_session))
                stack.enter_context(patch.object(crm_views,'trainers',return_value=[]))
                stack.enter_context(patch.object(enrollments,'management_get',return_value=[{'user_id':'learner','name':'Learner'}]))
                stack.enter_context(patch.object(attachments,'upload_file',return_value='https://example.test/file.pdf'))
                file_cleanup=stack.enter_context(patch.object(attachments,'remove_stored_files'))
                upload=stack.enter_context(patch.object(program_writes,'upload_file',return_value='https://example.test/new.png'))
                cleanup=stack.enter_context(patch.object(program_writes,'remove_stored_files'))
                client=stack.enter_context(TestClient(app))
                fields = {'title': 'Fixture', 'description': 'Course description', 'liveLink': 'https://example.test/live'}
                files = {'picture': ('image.png', b'fixture-image', 'image/png')}
                response = client.post('/api/lms/training-programs', data=fields, files=files)
                assert response.status_code == 201, response.status_code
                row = response.json()
                assert row['users'] == [] and row['modulesOrder'] == []
                path = f'/api/lms/training-programs/{row["id"]}'
                assert client.put(path, data={**fields, 'title': 'Edited'}).status_code == 200
                cleanup.assert_not_called()
                assert client.put(path, data=fields, files=files).status_code == 200
                cleanup.assert_called_once_with(['https://example.test/new.png'])
                assert client.delete(path).status_code == 200
                assert connection.scalar(text('SELECT archived FROM "TrainingProgram" WHERE id=:id'), {'id': row['id']})
                assert client.put('/api/lms/training-programs/99999', data=fields).status_code == 404
                assert client.post('/api/lms/training-programs', data={**fields, 'liveLink': 'javascript:alert(1)'}, files=files).status_code == 422
                assert client.post('/api/lms/training-programs', data=fields, files={'picture': ('bad.html', b'x', 'text/html')}).status_code == 422
                print('SQLAlchemy course creation/edit/archive, validation and image lifecycle: passed')
                assert client.get('/api/lms/settings').json()['id'] == 1
                response = client.put('/api/lms/settings', json={'platformName': 'Fixture LMS'})
                assert response.status_code == 200, response.status_code
                assert response.json()['platformName'] == 'Fixture LMS'
                assert client.put('/api/lms/settings', json={'maintenanceMode': True}).status_code == 200
                assert client.get('/api/lms/settings').json()['platformName'] == 'Fixture LMS'
                assert client.put('/api/lms/settings', json={'id': 2}).status_code == 422
                assert client.put('/api/lms/settings', json={'timezone': 'unknown/zone'}).status_code == 422
                print('SQLAlchemy settings upsert, partial update and validation: passed')
                enrollment_path = path + '/bulk-enroll'
                assert client.post(enrollment_path, json='learner@example.test').json()[0]['result'] == 'success'
                assert client.post(enrollment_path, json='learner@example.test').json()[0]['message'] == 'User already enrolled'
                assert client.post('/api/lms/training-programs/unenroll', json={'trainingProgramId': row['id'], 'userId': 'learner'}).status_code == 200
                assert connection.scalar(text('SELECT status FROM "Enrollment" WHERE "userId"=\'learner\'')) == 'CANCELLED'
                connection.exec_driver_sql('UPDATE "Enrollment" SET "expiresAt"=now()-interval \'1 day\',"progressPct"=50')
                assert client.post(enrollment_path, json='learner@example.test').json()[0]['result'] == 'success'
                result = connection.execute(text('SELECT status,"expiresAt","progressPct" FROM "Enrollment"')).mappings().one()
                assert result['status'] == 'ACTIVE' and result['expiresAt'] is None and result['progressPct'] == 50
                assert client.post(path+'/bulk-unenroll', json={'userIds': ['learner']}).status_code == 200
                assert connection.scalar(text('SELECT users FROM "TrainingProgram" WHERE id=:id'), {'id': row['id']}) == []
                events = client.get(path+'/app-events?type=TRAINING_PROGRAM_ACCESS').json()
                assert len(events) == 4 and all(e['userId'] == 'admin' for e in events)
                print('Enrollment cancellation, reactivation, retained progress and atomic audit: passed')
                attachment_fields = {'title': 'Syllabus', 'type': 'resourceFile', 'trainingProgramId': row['id']}
                attachment_file = {'attachment': ('syllabus.pdf', b'fixture', 'application/pdf')}
                response = client.post('/api/lms/attachments', data=attachment_fields, files=attachment_file)
                assert response.status_code == 201, response.status_code
                attachment_id = response.json()['id']
                assert response.json()['resourceFilesTrainingProgramId'] == row['id']
                assert client.delete(f'/api/lms/attachments/{attachment_id}').status_code == 200
                file_cleanup.assert_called_once_with(['https://example.test/file.pdf'])
                assert client.post('/api/lms/attachments', data={**attachment_fields, 'trainingProgramId': 99999}, files=attachment_file).status_code == 404
                assert client.post('/api/lms/attachments', data={**attachment_fields, 'type': 'topicFile'}, files=attachment_file).status_code == 422
                print('Attachment ownership, parent validation and committed storage cleanup: passed')
                with patch.object(user_admin, 'management_get', side_effect=lambda path, params: {'name': 'trainer'} if path.startswith('roles/') else {'name': 'Trainer', 'email': 'trainer@example.test'}), \
                     patch.object(user_admin, 'management_list', return_value=[]), \
                     patch.object(user_admin, 'management_write'):
                    assert client.post('/api/lms/users/assign-role', json={'userId': 'trainer-fixture', 'roleId': 'trainer-role'}).status_code == 200
                    assert connection.scalar(text('SELECT active FROM "TrainerProfile" WHERE "userId"=\'trainer-fixture\''))
                with patch.object(user_admin, 'management_get', return_value={'name': 'trainee'}), \
                     patch.object(user_admin, 'management_write', side_effect=[{'user_id': 'trainee-fixture'}, None]):
                    response = client.post('/api/lms/users/create', json={'email': 'fixture@example.test', 'password': 'FixtureOnly!0123', 'name': 'Fixture', 'roleId': 'trainee-role'})
                    assert response.status_code == 200 and response.json()['traineeId'] == 'FSI1'
                print('SQLAlchemy trainer activation and permanent trainee ID creation: passed')
                account = {'email': 'account@example.test', 'label': 'Fixture', 'appPassword': 'fixture password', 'isDefault': True}
                response = client.post('/api/lms/email-accounts', json=account)
                assert response.status_code == 201 and 'appPassword' not in response.json()
                account_id = response.json()['id']
                response = client.post('/api/lms/email-accounts', json={**account, 'email': 'second@example.test'})
                assert response.status_code == 201
                accounts = client.get('/api/lms/email-accounts').json()
                assert len(accounts) == 2 and sum(a['isDefault'] for a in accounts) == 1
                assert all('appPassword' not in a for a in accounts)
                assert client.post('/api/lms/email-accounts', json=account).status_code == 409
                assert sum(a['isDefault'] for a in client.get('/api/lms/email-accounts').json()) == 1
                assert client.patch(f'/api/lms/email-accounts/{account_id}', json={'isDefault': True}).status_code == 200
                assert client.delete(f'/api/lms/email-accounts/{account_id}').status_code == 200
                connection.exec_driver_sql('''INSERT INTO "EmailLog" ("to",subject,body,"sentBy") VALUES ('test@example.test','Fixture','Body','admin')''')
                logs = client.get('/api/lms/email-logs?search=Fixture').json()
                assert logs['total'] == 1 and logs['sentCount'] == 1 and logs['failedCount'] == 0
                assert client.get('/api/lms/email-logs?search=%25').json()['total'] == 0
                print('Email account secret redaction, atomic default switch, duplicate rollback and log filtering: passed')
                from fastapi import HTTPException
                mail_body = {'to': 'recipient@example.test', 'subject': 'Fixture message', 'body': 'Fixture body'}
                with patch.object(mail_api, 'send_message') as delivery:
                    assert client.post('/api/lms/emails/send', json=mail_body).status_code == 200
                    delivery.assert_called_once()
                with patch.object(mail_api, 'send_message', side_effect=HTTPException(503, 'Provider unavailable')):
                    assert client.post('/api/lms/emails/send', json=mail_body).status_code == 503
                statuses = connection.execute(text('SELECT status FROM "EmailLog" WHERE subject=\'Fixture message\' ORDER BY id')).scalars().all()
                assert statuses == ['SENT','FAILED']
                print('Mail success/failure audit records: passed; provider mocked, no messages sent')
                crm_body={'firstName':'CRMFixture','lastName':'Lead','phoneNumber':'9999999999','email':'lead@example.test',
                    'totalFee':'100.00','paid':'25.10','trainingProgramId':row['id'],'assignedTrainer':'Unassigned','status':'LEAD'}
                response=client.post('/api/lms/crm',data=crm_body)
                assert response.status_code==201, response.status_code
                crm_path=f'/api/lms/crm/{response.json()["id"]}'
                assert response.json()['due']=='74.90'
                assert client.post('/api/lms/crm',data={**crm_body,'paid':'101.00'}).status_code==422
                assert client.post(crm_path+'/follow-up').status_code==400
                crm_body['followUpDate']='2026-10-10T12:00:00Z'
                assert client.put(crm_path,data=crm_body).status_code==200
                assert client.post(crm_path+'/follow-up').json()['followUpCompletedBy']=='admin@example.test'
                assert client.delete(crm_path+'/follow-up').json()['followUpCompletedAt'] is None
                assert len(client.get(crm_path+'/activity').json())==4
                overview=client.get('/api/lms/crm/overview?search=CRMFixture').json()
                assert overview['pagination']['total']==1 and overview['records'][0]['due']=='74.90'
                assert 'CRMFixture' in client.get('/api/lms/crm/export?search=CRMFixture').text
                connection.execute(text('UPDATE "TrainingProgram" SET archived=false WHERE id=:id'), {'id':row['id']})
                connection.execute(text('INSERT INTO "TrainingBatch" (id,name,"trainingProgramId",capacity,"updatedAt") VALUES (501,\'Full\',:id,0,now())'), {'id':row['id']})
                with patch.object(crm_onboarding,'roles_list',return_value=[{'id':'role-trainee','name':'trainee'}]), \
                     patch.object(crm_onboarding,'management_get',return_value=[{'user_id':'crm-learner','name':'Lead','email':'lead@example.test'}]), \
                     patch.object(crm_onboarding,'management_list',return_value=[]), \
                     patch.object(crm_onboarding,'management_write') as identity_write:
                    assert client.post(crm_path+'/onboard',json={'trainingBatchId':501}).status_code==409
                    identity_write.assert_not_called()
                    linked=client.post(crm_path+'/onboard',json={'trainingBatchId':None})
                    assert linked.status_code==200,linked.status_code
                    assert client.post(crm_path+'/onboard',json={'trainingBatchId':None}).json()['traineeId']==linked.json()['traineeId']
                assert connection.scalar(text('SELECT count(*) FROM "Enrollment" WHERE "userId"=\'crm-learner\''))==1
                assert client.put(crm_path,data={**crm_body,'email':'changed@example.test'}).status_code==409
                assert client.delete(crm_path).status_code==204
                assert connection.scalar(text('SELECT count(*) FROM "CRMActivity" WHERE type=\'DELETED\' AND "crmId" IS NULL'))==1
                print('CRM decimal payments, follow-ups, linked-record protection, full-batch rejection and idempotent onboarding: passed')
                app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee', permissions=frozenset(['read:my-training']))
                assert client.get('/api/lms/settings').status_code == 403
                assert client.post('/api/lms/training-programs', data=fields, files=files).status_code == 403
                assert client.delete(path).status_code == 403
                assert client.post(enrollment_path, json='learner@example.test').status_code == 403
                assert client.post('/api/lms/attachments', data=attachment_fields, files=attachment_file).status_code == 403
                print('Trainee cannot change settings or training programs: passed')
        finally:
            transaction.rollback()
finally:
    app.dependency_overrides.clear()
    close_engine()
