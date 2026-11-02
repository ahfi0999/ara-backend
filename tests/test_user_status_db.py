"""Opt-in SQL boundary checks. Only connection-local temporary tables are written."""
import os
import pytest
from app.database import CoreConnection
from app.orm import engine
from app.user_directory import status_facts, account_status

@pytest.mark.skipif(os.getenv('DASHBOARD_DB_TESTS') != '1', reason='Opt-in PostgreSQL test')
def test_enrollment_expiry_and_completion():
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            connection.exec_driver_sql('CREATE TEMP TABLE "TraineeAccessState" ("userId" text,"manualHold" boolean,"identityBlocked" boolean) ON COMMIT DROP')
            connection.exec_driver_sql('CREATE TEMP TABLE "Enrollment" ("userId" text,status text,"expiresAt" timestamptz) ON COMMIT DROP')
            connection.exec_driver_sql('CREATE TEMP TABLE "TrainerProfile" ("userId" text,active boolean) ON COMMIT DROP')
            connection.exec_driver_sql('''INSERT INTO "Enrollment" VALUES
                ('expired','ACTIVE',now()-interval '1 second'),
                ('boundary','ACTIVE',now()), ('future','ACTIVE',now()+interval '1 second'),
                ('unlimited','ACTIVE',NULL), ('complete','COMPLETED',now()-interval '1 day'),
                ('mixed','COMPLETED',NULL), ('mixed','ACTIVE',NULL),
                ('partial','COMPLETED',NULL), ('partial','CANCELLED',NULL)''')
            connection.exec_driver_sql('INSERT INTO "TrainerProfile" VALUES (\'trainer\',true)')
            ids = ['expired', 'boundary', 'future', 'unlimited', 'complete', 'mixed', 'partial', 'trainer']
            facts, profiles = status_facts(CoreConnection(connection), ids)
            statuses = {uid: account_status(False, ['trainee'], facts.get(uid)) for uid in ids}
            assert statuses == {'expired': 'Blocked', 'boundary': 'Blocked', 'future': 'Active',
                'unlimited': 'Active', 'complete': 'Blocked', 'mixed': 'Active', 'partial': 'Inactive', 'trainer': 'Inactive'}
            assert profiles['trainer'] is True
        finally:
            transaction.rollback()


@pytest.mark.skipif(os.getenv('DASHBOARD_DB_TESTS') != '1', reason='Opt-in PostgreSQL test')
def test_trainee_endpoint_returns_shared_statuses(monkeypatch):
    from contextlib import contextmanager
    from app import trainees
    users = [dict(id=uid, name=uid, email=uid+'@example.test', blocked=uid == 'blocked',
        roles=[{'roleName': 'trainee'}]) for uid in ['active', 'blocked', 'completed', 'inactive']]
    monkeypatch.setattr(trainees, 'directory', lambda: (users, []))
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for statement in [
                'CREATE TEMP TABLE "TraineeAccessState" ("userId" text,"manualHold" boolean,"identityBlocked" boolean) ON COMMIT DROP',
                'CREATE TEMP SEQUENCE trainee_id_sequence',
                'CREATE TEMP TABLE "User" (id text PRIMARY KEY,name text,email text,"traineeId" text) ON COMMIT DROP',
                'CREATE TEMP TABLE "Enrollment" ("userId" text,status text,"expiresAt" timestamptz,"progressPct" int) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainerProfile" ("userId" text,active boolean) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingCertificate" ("userId" text,"revokedAt" timestamptz) ON COMMIT DROP',
                'CREATE TEMP TABLE "AppEvent" ("userId" text,"createdAt" timestamptz) ON COMMIT DROP',
            ]:
                connection.exec_driver_sql(statement)
            connection.exec_driver_sql('''INSERT INTO "Enrollment" VALUES
                ('active','ACTIVE',NULL,0), ('blocked','ACTIVE',NULL,10), ('completed','COMPLETED',NULL,100)''')
            @contextmanager
            def temporary_connection():
                yield CoreConnection(connection)
            monkeypatch.setattr(trainees, 'lms_connection', temporary_connection)
            result = trainees.trainees()
            assert {u['id']:u['status'] for u in result} == {
                'active':'Active', 'blocked':'Blocked', 'completed':'Completed', 'inactive':'Inactive'}
            assert all(u['traineeId'].startswith('FSI') for u in result)
            assert len({u['traineeId'] for u in result}) == 4
        finally:
            transaction.rollback()
