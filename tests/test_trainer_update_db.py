"""Opt-in transaction tests using only temporary, rollback-only tables."""
import os
from contextlib import contextmanager
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from app import trainer_admin
from app.auth import Principal
from app.database import CoreConnection
from app.orm import engine


@pytest.fixture
def workflow(monkeypatch):
    if os.getenv('DASHBOARD_DB_TESTS') != '1':
        pytest.skip('Opt-in isolated PostgreSQL test')
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for sql in [
                'CREATE TEMP TABLE "User" (id text PRIMARY KEY,name text,email text) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingProgram" (id int PRIMARY KEY,archived bool) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingBatch" (id int PRIMARY KEY,"trainingProgramId" int) ON COMMIT DROP',
                '''CREATE TEMP TABLE "TrainerProfile" ("userId" text PRIMARY KEY,bio text,expertise text[],active bool,
                    "updatedAt" timestamp) ON COMMIT DROP''',
                'CREATE TEMP TABLE "TrainerProgramAssignment" ("trainerId" text,"trainingProgramId" int) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainerBatchAssignment" ("trainerId" text,"trainingBatchId" int) ON COMMIT DROP',
                '''CREATE TEMP TABLE "TraineeAccessAudit" (id bigint GENERATED ALWAYS AS IDENTITY,
                    "userId" text,"actorId" text,action text,detail jsonb,"createdAt" timestamptz DEFAULT now()) ON COMMIT DROP''',
                '''INSERT INTO "TrainingProgram" VALUES (1,false),(2,true),(3,true)''',
                '''INSERT INTO "TrainingBatch" VALUES (1,1),(2,2),(3,3)''',
                '''INSERT INTO "TrainerProfile" VALUES ('trainer','Before',ARRAY[]::text[],true,now())''',
                '''INSERT INTO "TrainerProgramAssignment" VALUES ('trainer',2)''',
                '''INSERT INTO "TrainerBatchAssignment" VALUES ('trainer',2)''',
            ]:
                connection.exec_driver_sql(sql)
            db = CoreConnection(connection)
            @contextmanager
            def core():
                with connection.begin_nested():
                    yield db
            monkeypatch.setattr(trainer_admin, 'lms_connection', core)
            monkeypatch.setattr(trainer_admin, 'management_get', lambda path, params:
                [{'name': 'trainer'}] if path.endswith('/roles') else {'name': 'Example', 'email': 'test@example.test'})
            patch = Mock()
            monkeypatch.setattr(trainer_admin, 'management_patch', patch)
            yield db, patch
        finally:
            transaction.rollback()


def payload(**changes):
    return trainer_admin.TrainerProfileInput(userId='trainer', bio='After', phone='123', address='Test address',
        **{'trainingProgramIds': [2], 'trainingBatchIds': [2], **changes})


actor = Principal(subject='test-admin', permissions=frozenset())


def test_contact_edit_preserves_existing_archived_assignments_and_atomic_audit(workflow):
    db, patch = workflow
    trainer_admin.save_trainer(payload(), actor)
    assert db.execute('SELECT bio FROM "TrainerProfile"').fetchone()['bio'] == 'After'
    assert db.execute('SELECT "trainingBatchId" FROM "TrainerBatchAssignment"').fetchone()['trainingBatchId'] == 2
    activity = db.execute('SELECT * FROM "TraineeAccessAudit"').fetchone()
    assert activity['actorId'] == 'test-admin'
    assert 'Test address' not in str(activity['detail'])
    patch.assert_called_once()


def test_new_archived_assignment_is_rejected_without_changes(workflow):
    db, patch = workflow
    with pytest.raises(HTTPException) as error:
        trainer_admin.save_trainer(payload(trainingProgramIds=[3], trainingBatchIds=[3]), actor)
    assert error.value.status_code == 400
    assert db.execute('SELECT bio FROM "TrainerProfile"').fetchone()['bio'] == 'Before'
    assert db.execute('SELECT count(*) AS n FROM "TraineeAccessAudit"').fetchone()['n'] == 0
    patch.assert_not_called()


def test_provider_failure_rolls_back_profile_and_audit(workflow):
    db, patch = workflow
    patch.side_effect = HTTPException(503, 'Identity unavailable')
    with pytest.raises(HTTPException):
        trainer_admin.save_trainer(payload(), actor)
    assert db.execute('SELECT bio FROM "TrainerProfile"').fetchone()['bio'] == 'Before'
    assert db.execute('SELECT count(*) AS n FROM "TraineeAccessAudit"').fetchone()['n'] == 0
