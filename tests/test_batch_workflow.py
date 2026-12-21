import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import batch_workflow as m
from app.auth import Principal, authenticate
from app.database import CoreConnection
from app.orm import engine

ADMIN = Principal(subject='test-admin', permissions={'admin:dashboards'})
BASE = '/api/lms/batch-workflow'


def test_staff_permission_required():
    app = FastAPI(); app.include_router(m.router)
    client = TestClient(app)
    assert client.get(BASE).status_code == 401
    app.dependency_overrides[authenticate] = lambda: Principal(subject='student',permissions={'read:my-training'})
    for method, path in [('GET',''),('GET','/1'),('POST',''),('PUT','/1'),('POST','/1/trainees'),('PUT','/1/attendance'),
                         ('GET','/attendance'),('GET','/attendance/1'),('POST','/attendance/trainee')]:
        assert client.request(method,BASE+path,json={}).status_code == 403


def test_attendance_overview_is_not_read_as_a_batch_id(monkeypatch):
    class Empty:
        def execute(self, *args): return self
        def fetchone(self): return {'name': None}
    @contextmanager
    def connect(): yield Empty()
    monkeypatch.setattr(m, 'lms_connection', connect)
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    response = TestClient(app).get(BASE + '/attendance')
    assert response.status_code == 200 and response.json() == {'ready': False, 'batches': []}


def test_attendance_rate_counts_late_as_attended_and_leaves_out_excused():
    assert m.attendance_rate(3, 1) == 75
    assert m.attendance_rate(0, 0) is None


def test_invalid_batch_dates():
    with pytest.raises(ValueError):
        m.BatchInput(name='Test',trainingProgramId=1,startDate='2026-12-01',endDate='2026-11-01',capacity=30)


@pytest.fixture
def db(monkeypatch):
    if os.getenv('DASHBOARD_DB_TESTS') != '1':
        pytest.skip('Opt-in temporary-table PostgreSQL tests')
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            definitions = [
                'CREATE TEMP SEQUENCE trainee_id_sequence',
                'CREATE TEMP TABLE "User" (id text PRIMARY KEY,name text,email text,"traineeId" text)',
                'CREATE TEMP TABLE "TrainingProgram" (id int PRIMARY KEY,title text,archived bool DEFAULT false,users text[] DEFAULT ARRAY[]::text[],"updatedAt" timestamp DEFAULT now())',
                '''CREATE TEMP TABLE "TrainingBatch" (id serial PRIMARY KEY,name text,"trainingProgramId" int,trainer text,
                    "startDate" timestamp,"endDate" timestamp,capacity int,status text,"createdAt" timestamp DEFAULT now(),"updatedAt" timestamp DEFAULT now())''',
                'CREATE TEMP TABLE "TrainerProfile" ("userId" text,active bool)',
                'CREATE TEMP TABLE "TrainerBatchAssignment" ("trainerId" text,"trainingBatchId" int)',
                '''CREATE TEMP TABLE "Enrollment" (id serial PRIMARY KEY,"userId" text,"trainingProgramId" int,"trainingBatchId" int,status text,
                    "enrolledAt" timestamp,"expiresAt" timestamp,"enrolledBy" text,"progressPct" int DEFAULT 0,"updatedAt" timestamp,UNIQUE("userId","trainingProgramId"))''',
                'CREATE TEMP TABLE "TraineeAccessAudit" ("userId" text,"actorId" text,action text,detail jsonb)',
                '''CREATE TEMP TABLE "ZoomSession" (id text PRIMARY KEY,"trainingBatchId" int,title text,"scheduledStart" timestamp,"durationMinutes" int,"trainerId" text)''',
            ]
            for sql in definitions: connection.exec_driver_sql(sql)
            migration = (Path(__file__).resolve().parents[1]/'migrations/20261021_batch_attendance.sql').read_text()
            connection.exec_driver_sql(migration.replace('CREATE TABLE IF NOT EXISTS','CREATE TEMP TABLE'))
            core = CoreConnection(connection)
            @contextmanager
            def connect():
                with connection.begin_nested(): yield core
            monkeypatch.setattr(m, 'lms_connection', connect)
            monkeypatch.setattr(m, 'management_get', lambda path,params: [dict(user_id=params['email'])])
            monkeypatch.setattr(m, 'trainee_identity', lambda uid: dict(user_id=uid,email=uid,name='Test trainee'))
            core.execute('INSERT INTO "TrainingProgram" (id,title) VALUES (1,\'Python\'),(2,\'Web\')')
            core.execute('INSERT INTO "User" (id,name,email) VALUES (\'trainer\',\'Trainer\',\'trainer@example.com\')')
            core.execute('INSERT INTO "TrainerProfile" VALUES (\'trainer\',true)')
            yield core
        finally:
            transaction.rollback()


def create(capacity=2, **kwargs):
    body = m.BatchInput(name='Morning',trainingProgramId=1,trainerIds=['trainer'],startDate='2026-10-01',endDate='2026-12-31',capacity=capacity,**kwargs)
    return m.create(body,ADMIN)['id']


def test_enrollment_capacity_identity_and_no_transfer(db):
    first = create(capacity=1); second = create()
    assert m.add_one(first,'one@example.com',ADMIN) == 'Added to batch'
    assert m.add_one(first,'one@example.com',ADMIN) == 'Already in this batch'
    with pytest.raises(HTTPException) as full:
        m.add_one(first,'two@example.com',ADMIN)
    assert full.value.status_code == 409
    with pytest.raises(HTTPException) as transfer:
        m.add_one(second,'one@example.com',ADMIN)
    assert 'another batch' in transfer.value.detail
    assert db.execute('SELECT count(*) AS n FROM "Enrollment"').fetchone()['n'] == 1
    assert db.execute('SELECT count(*) AS n FROM "User" WHERE email=\'one@example.com\'').fetchone()['n'] == 1
    assert m.detail(first,ADMIN)['trainees'][0]['email'] == 'one@example.com'
    assert m.index(ADMIN)['batches'][-1]['enrolled'] == 1


def test_unassigned_keeps_dates_and_expired_is_rejected(db):
    batch = create()
    m.add_one(batch,'one@example.com',ADMIN)
    before = db.execute('SELECT "expiresAt" FROM "Enrollment"').fetchone()['expiresAt']
    db.execute('UPDATE "Enrollment" SET "trainingBatchId"=NULL')
    m.add_one(batch,'one@example.com',ADMIN)
    assert db.execute('SELECT "expiresAt" FROM "Enrollment"').fetchone()['expiresAt'] == before
    db.execute('UPDATE "Enrollment" SET "expiresAt"=now()-interval \'1 day\'')
    with pytest.raises(HTTPException) as expired: m.add_one(batch,'one@example.com',ADMIN)
    assert 'renewal' in expired.value.detail


def test_update_cannot_shrink_or_change_course(db):
    batch=create();m.add_one(batch,'one@example.com',ADMIN);m.add_one(batch,'two@example.com',ADMIN)
    body=m.BatchInput(name='Changed',trainingProgramId=1,startDate='2026-10-01',endDate='2026-12-31',capacity=1)
    with pytest.raises(HTTPException):m.update(batch,body,ADMIN)
    body.capacity=3;body.trainingProgramId=2
    with pytest.raises(HTTPException):m.update(batch,body,ADMIN)
    assert m.detail(batch,ADMIN)['batch']['name']=='Morning'


def test_attendance_is_batch_scoped_and_atomic(db):
    batch=create();other=create();m.add_one(batch,'one@example.com',ADMIN)
    db.execute('''INSERT INTO "ZoomSession" VALUES ('session',%s,'Lesson',now()-interval '1 day',60,'trainer')''',(batch,))
    body=m.AttendanceInput(sessionId='session',marks=[dict(email='one@example.com',status='PRESENT')])
    with pytest.raises(HTTPException):m.mark_attendance(other,body,ADMIN)
    m.mark_attendance(batch,body,ADMIN)
    assert m.detail(batch,ADMIN)['attendance'][0]['status']=='PRESENT'
    body.marks[0].status='ABSENT';body.marks.append(m.AttendanceMark(email='outsider@example.com',status='PRESENT'))
    with pytest.raises(HTTPException):m.mark_attendance(batch,body,ADMIN)
    assert m.detail(batch,ADMIN)['attendance'][0]['status']=='PRESENT'


def test_partial_import_reports_per_email(db):
    batch=create(capacity=1)
    result=m.add_trainees(batch,m.AddTrainees(emails=['one@example.com','two@example.com']),ADMIN)
    assert [r['success'] for r in result['results']]==[True,False]


def test_attendance_summary_per_batch_and_trainee(db):
    batch=create(capacity=3);m.add_one(batch,'one@example.com',ADMIN);m.add_one(batch,'two@example.com',ADMIN)
    m.add_one(batch,'gone@example.com',ADMIN)
    db.execute('UPDATE "Enrollment" e SET status=\'CANCELLED\' FROM "User" u WHERE u.id=e."userId" AND u.email=\'gone@example.com\'')
    db.execute('''INSERT INTO "ZoomSession" VALUES ('s1',%s,'One',now()-interval '2 days',60,'trainer'),
        ('s2',%s,'Two',now()-interval '1 day',60,'trainer'),('s3',%s,'Later',now()+interval '1 day',60,'trainer')''',(batch,batch,batch))
    m.mark_attendance(batch,m.AttendanceInput(sessionId='s1',marks=[dict(email='one@example.com',status='PRESENT'),
        dict(email='two@example.com',status='LATE')]),ADMIN)
    m.mark_attendance(batch,m.AttendanceInput(sessionId='s2',marks=[dict(email='one@example.com',status='ABSENT'),
        dict(email='two@example.com',status='EXCUSED')]),ADMIN)
    overview=m.attendance_overview(ADMIN)['batches']
    assert [(b['id'],b['held'],b['marked'],b['attended'],b['absent'],b['rate']) for b in overview]==[(batch,2,2,2,1,67)]
    detail=m.batch_attendance(batch,ADMIN)
    assert (detail['held'],detail['marked'])==(2,2)
    assert [(t['email'],t['present'],t['late'],t['absent'],t['excused'],t['rate']) for t in detail['trainees']]==[
        ('one@example.com',1,0,1,0,50),('two@example.com',0,1,0,1,100)]
    one=m.trainee_attendance(m.TraineeEmail(email=' ONE@example.com '),ADMIN)
    assert one=={'matched':True,'counts':{'present':1,'late':0,'absent':1,'excused':0},'percentage':50}
    assert m.trainee_attendance(m.TraineeEmail(email='nobody@example.com'),ADMIN)['matched'] is False
