import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
import pytest
from app import trainee_management as module, database, user_admin, program_content
from app.auth import Principal, authenticate
from app.database import CoreConnection
from app.orm import engine
from app.trainee_access import TraineeProfile, six_months
from app.user_directory import account_status, status_facts

PROFILE = dict(firstName='Test', lastName='Trainee', dateOfBirth='2000-01-01',
    gender='Other', nationality='Indian', country='India')
BASE = '/api/lms/admin/trainee-management'


@pytest.mark.parametrize('start,expected', [('2026-08-31', '2027-02-28'),
    ('2023-08-31', '2024-02-29'), ('2026-10-11', '2027-04-11')])
def test_six_calendar_months(start, expected):
    assert six_months(datetime.fromisoformat(start)).date().isoformat() == expected


@pytest.mark.parametrize('changes', [{'firstName': ' '}, {'lastName': ''}, {'nationality': ' '},
    {'gender': ''}, {'country': 'UK'}, {'dateOfBirth': '2099-01-01'}, {'dateOfBirth': '1899-01-01'}])
def test_required_profile_validation(changes):
    with pytest.raises(ValueError):
        TraineeProfile(**{**PROFILE, **changes})


def test_admin_boundary():
    app = FastAPI()
    app.include_router(module.router)
    client = TestClient(app)
    assert client.get(BASE + '?email=a@example.test').status_code == 401
    app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee', permissions={'read:my-training'})
    for method, path, payload in [('GET', '?email=a@example.test', None), ('PUT', '/profile', {}),
        ('PUT', '/hold', {}), ('POST', '/enrollments', {}), ('POST', '/enrollments/1/renew', {}),
        ('PATCH', '/enrollments/1/batch', {})]:
        assert client.request(method, BASE + path, json=payload).status_code == 403


@pytest.fixture
def workflow(monkeypatch):
    if os.getenv('DASHBOARD_DB_TESTS') != '1':
        pytest.skip('Opt-in isolated PostgreSQL test')
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            statements = [
                'CREATE TEMP SEQUENCE trainee_id_sequence',
                'CREATE TEMP TABLE "User" (id text PRIMARY KEY,name text,email text,"traineeId" text UNIQUE) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingProgram" (id int PRIMARY KEY,title text,archived boolean DEFAULT false,users text[] DEFAULT ARRAY[]::text[],"updatedAt" timestamp DEFAULT now()) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingBatch" (id int PRIMARY KEY,"trainingProgramId" int,name text,status text,capacity int) ON COMMIT DROP',
                '''CREATE TEMP TABLE "Enrollment" (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    "userId" text,"trainingProgramId" int,"trainingBatchId" int,status text,
                    "enrolledAt" timestamp,"expiresAt" timestamp,"enrolledBy" text,"startedAt" timestamp,
                    "completedAt" timestamp,"progressPct" int DEFAULT 0,"updatedAt" timestamp,
                    UNIQUE ("userId","trainingProgramId")) ON COMMIT DROP''',
                'CREATE TEMP TABLE "TrainerProfile" ("userId" text,active boolean,"updatedAt" timestamp) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingCertificate" (id int,serial text,"issuedAt" timestamp,"revokedAt" timestamp,"trainingProgramId" int,"userId" text) ON COMMIT DROP',
            ]
            for sql in statements:
                connection.exec_driver_sql(sql)
            migration = (Path(__file__).resolve().parents[1] / 'migrations/20261011_trainee_access.sql').read_text()
            # The same schema, shadowed by temporary tables; never write application records.
            for statement in migration.split(';'):
                if 'CREATE TABLE' in statement:
                    connection.exec_driver_sql(statement.replace('CREATE TABLE IF NOT EXISTS', 'CREATE TEMP TABLE') + ' ON COMMIT DROP')
            connection.exec_driver_sql('''INSERT INTO "TrainingProgram" (id,title) VALUES (1,'Web'),(2,'Data')''')
            connection.exec_driver_sql('''INSERT INTO "TrainingBatch" VALUES
                (1,1,'Morning','UPCOMING',1),(2,2,'Wrong course','RUNNING',30),(3,1,'Done','COMPLETED',30),(4,1,'Evening','RUNNING',30)''')
            db = CoreConnection(connection)
            identities = {'trainee': dict(user_id='trainee', name='Test Trainee', email='test@example.test', blocked=False)}
            def get(path, params=None):
                if path == 'users-by-email': return list(identities.values())
                if path.startswith('roles/'): return {'name': 'trainee'}
                return identities['trainee']
            def patch(path, body):
                identities['trainee'].update(body)
                return identities['trainee']
            @contextmanager
            def core():
                with connection.begin_nested(): yield db
            @contextmanager
            def orm():
                with Session(connection, join_transaction_mode='create_savepoint') as session:
                    with session.begin(): yield session
            for target in [module, database, program_content]:
                monkeypatch.setattr(target, 'lms_connection', core)
            monkeypatch.setattr(user_admin, 'unit_of_work', orm)
            for target in [module, user_admin]:
                monkeypatch.setattr(target, 'management_get', get)
                monkeypatch.setattr(target, 'management_list', lambda *a: [{'id': 'role', 'name': 'trainee'}])
                monkeypatch.setattr(target, 'management_patch', patch)
            monkeypatch.setattr(user_admin, 'management_write', lambda *a: identities['trainee'])
            monkeypatch.setattr(program_content, 'read_content', lambda *a: {'video': 'authorized-test-video'})
            app = FastAPI()
            app.include_router(module.router)
            app.include_router(user_admin.router)
            app.include_router(program_content.router)
            admin = Principal(subject='admin', permissions={'admin:dashboards'})
            trainee = Principal(subject='trainee', permissions={'read:my-training'})
            app.dependency_overrides[authenticate] = lambda: admin
            with TestClient(app) as client:
                yield client, db, app, admin, trainee
        finally:
            transaction.rollback()


def enroll(client, **changes):
    return client.post(BASE + '/enrollments', json=dict(userId='trainee', trainingProgramId=1,
        enrolledOn=datetime.now(timezone.utc).date().isoformat(), **changes))


def test_create_profile_enroll_hold_expire_renew_and_video_boundary(workflow):
    client, db, app, admin, trainee = workflow
    response = client.post('/api/lms/users/create', json=dict(name='Test Trainee', email='test@example.test',
        password='test-only-password', roleId='role', profile=PROFILE))
    assert response.status_code == 200, response.text
    assert response.json()['traineeId'].startswith('FSI')
    assert enroll(client, trainingBatchId=1).status_code == 201
    assert enroll(client).status_code == 409
    data = client.get(BASE + '?email=test@example.test').json()
    assert data['profile'] == PROFILE
    enrollment = data['enrollments'][0]
    assert datetime.fromisoformat(enrollment['expiresAt']) == six_months(datetime.fromisoformat(enrollment['enrolledAt']))
    eid = enrollment['id']
    def video(allowed):
        app.dependency_overrides[authenticate] = lambda: trainee
        response = client.get('/api/lms/training-programs/1/content')
        assert response.status_code == 200
        assert (response.json() is not None) == allowed
        app.dependency_overrides[authenticate] = lambda: admin
    video(True)
    assert client.put(BASE + '/hold', json=dict(userId='trainee', manualHold=True, reason='Payment review')).status_code == 200
    video(False)
    facts, _ = status_facts(db, ['trainee'])
    assert account_status(False, ['trainee'], facts['trainee']) == 'Inactive'
    db.execute('''UPDATE "Enrollment" SET "expiresAt"=now()-interval '1 day',"progressPct"=70 WHERE id=%s''', (eid,))
    assert account_status(False, ['trainee'], status_facts(db, ['trainee'])[0]['trainee']) == 'Blocked'
    future = six_months(datetime.now(timezone.utc)).date().isoformat()
    assert client.post(BASE + f'/enrollments/{eid}/renew', json=dict(userId='trainee', expiresOn=future, reason='Renewed after review')).status_code == 200
    video(False)  # Renewal cannot bypass a manual payment hold.
    assert client.put(BASE + '/hold', json=dict(userId='trainee', manualHold=False, reason='Payment verified')).status_code == 200
    video(True)
    assert client.post('/api/lms/users/block', json=dict(userId='trainee', blocked=True)).status_code == 200
    video(False)  # Even the previously issued token is denied at the content boundary.
    assert client.post('/api/lms/users/block', json=dict(userId='trainee', blocked=False)).status_code == 200
    video(True)
    result = client.get(BASE + '?email=test@example.test').json()
    assert result['enrollments'][0]['progressPct'] == 70
    assert any(h['action'] == 'Access renewed' for h in result['history'])


def test_batch_capacity_course_ownership_and_reassignment(workflow):
    client, db, *_ = workflow
    assert enroll(client, trainingBatchId=2).status_code == 400
    assert enroll(client, trainingBatchId=3).status_code == 400
    assert enroll(client, trainingBatchId=4).status_code == 201
    eid = db.execute('SELECT id FROM "Enrollment"').fetchone()['id']
    db.execute('''INSERT INTO "Enrollment" ("userId","trainingProgramId","trainingBatchId",status)
        VALUES ('other',1,1,'ACTIVE')''')
    path = BASE + f'/enrollments/{eid}/batch'
    assert client.patch(path, json=dict(userId='trainee', trainingBatchId=1, reason='Move batch')).status_code == 409
    assert client.patch(path, json=dict(userId='someone-else', trainingBatchId=4, reason='Move batch')).status_code == 404
    assert client.patch(path, json=dict(userId='trainee', trainingBatchId=None, reason='Remove batch')).status_code == 200
    assert db.execute('SELECT "trainingBatchId" FROM "Enrollment" WHERE id=%s', (eid,)).fetchone()['trainingBatchId'] is None


def test_invalid_renewals_and_profile_do_not_write(workflow):
    client, db, *_ = workflow
    assert client.put(BASE + '/profile', json=dict(userId='trainee', profile={**PROFILE, 'firstName': ' '})).status_code == 422
    assert enroll(client).status_code == 201
    eid = db.execute('SELECT id FROM "Enrollment"').fetchone()['id']
    assert client.post(BASE + f'/enrollments/{eid}/renew', json=dict(userId='trainee', expiresOn='2020-01-01', reason='Old date')).status_code == 400
    db.execute('UPDATE "Enrollment" SET "expiresAt"=NULL WHERE id=%s', (eid,))
    assert client.post(BASE + f'/enrollments/{eid}/renew', json=dict(userId='trainee', expiresOn='2099-01-01', reason='No need')).status_code == 400
    assert db.execute('SELECT "expiresAt" FROM "Enrollment" WHERE id=%s', (eid,)).fetchone()['expiresAt'] is None


def test_expiry_overrides_legacy_membership(workflow):
    client, db, app, admin, trainee = workflow
    enroll(client)
    db.execute('UPDATE "Enrollment" SET "expiresAt"=now()')
    app.dependency_overrides[authenticate] = lambda: trainee
    assert client.get('/api/lms/training-programs/1/content').json() is None
    assert db.execute('SELECT users FROM "TrainingProgram" WHERE id=1').fetchone()['users'] == ['trainee']
