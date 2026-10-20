"""Opt-in PostgreSQL checks using connection-local temporary tables only.

Run with DASHBOARD_DB_TESTS=1. No application records are modified.
"""
import os
from contextlib import contextmanager
from datetime import datetime, timezone
import pytest
from app import dashboard_overview as module
from app.database import CoreConnection
from app.orm import engine

pytestmark = pytest.mark.skipif(os.getenv('DASHBOARD_DB_TESTS') != '1', reason='Opt-in PostgreSQL tests')


@pytest.fixture
def db(monkeypatch):
    with engine().connect() as connection:
        transaction = connection.begin()
        try:
            for sql in [
                'CREATE TEMP TABLE "TraineeAccessState" ("userId" text,"manualHold" boolean,"identityBlocked" boolean) ON COMMIT DROP',
                'CREATE TEMP TABLE "Enrollment" ("userId" text, "trainingProgramId" int, status text, "enrolledAt" timestamptz, "expiresAt" timestamptz) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingProgram" (id int, archived boolean) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainingBatch" ("trainingProgramId" int, status text) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainerProfile" ("userId" text, active boolean) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainerProgramAssignment" ("trainerId" text) ON COMMIT DROP',
                'CREATE TEMP TABLE "TrainerBatchAssignment" ("trainerId" text) ON COMMIT DROP',
            ]:
                connection.exec_driver_sql(sql)

            @contextmanager
            def temporary_connection():
                yield CoreConnection(connection)

            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 15, 12, tzinfo=timezone.utc)

            monkeypatch.setattr(module, 'lms_connection', temporary_connection)
            monkeypatch.setattr(module, 'datetime', Clock)
            monkeypatch.setattr(module, 'trainee_users', lambda: [{'user_id': 'a'}, {'user_id': 'b'}, {'user_id': 'c'}, {'user_id': 'd'}])
            def directory(path, params=None):
                if path == 'users':
                    return [{'user_id': 'b'}, {'user_id': 'trainer-blocked'}]
                if path == 'roles':
                    return [{'id': 'trainers', 'name': 'trainer'}]
                return [{'user_id': x} for x in ['trainer-a', 'trainer-b', 'trainer-blocked']]
            monkeypatch.setattr(module, 'management_list', directory)
            yield connection
        finally:
            transaction.rollback()


def test_empty_enrollments_are_zero_not_missing(db):
    result = module.overview()
    assert result['trainee'] == {'total': 4, 'active': 0, 'enrolled': 0, 'expiring': 0}
    assert result['batch'] == {'total': 0, 'ongoing': 0, 'upcoming': 0, 'completed': 0}
    assert result['trainer']['unassigned'] == 3
    assert result['course'] == {
        'total': 0, 'live': 0, 'running': 0, 'upcoming': 0,
        'active': 0, 'archived': 0, 'enrolled': 0,
    }


def test_distinct_trainees_calendar_boundaries_and_blocked_accounts(db):
    db.exec_driver_sql('''INSERT INTO "Enrollment" VALUES
        ('a', 1, 'ACTIVE', '2026-12-01', '2026-12-31 23:59:59+00'),
        ('a', 2, 'ACTIVE', '2026-12-02', '2026-12-20'),
        ('b', 1, 'ACTIVE', '2026-12-03', '2027-01-01'),
        ('c', 1, 'EXPIRED', '2026-11-30 23:59:59+00', '2026-12-02'),
        ('d', 1, 'CANCELLED', '2027-01-01', '2026-12-21'),
        ('admin', 1, 'ACTIVE', '2026-12-04', '2026-12-30')''')
    result = module.overview()
    assert result['month'] == 'December 2026'
    assert result['trainee'] == {'total': 4, 'active': 1, 'enrolled': 2, 'expiring': 1}


def test_assignments_courses_and_batch_lifecycles(db):
    db.exec_driver_sql('''INSERT INTO "TrainerProfile" VALUES
        ('trainer-a', true), ('trainer-b', false), ('trainer-blocked', true), ('other-role', true)''')
    db.exec_driver_sql('''INSERT INTO "TrainerProgramAssignment" VALUES ('trainer-a'), ('trainer-a')''')
    db.exec_driver_sql('''INSERT INTO "TrainerBatchAssignment" VALUES ('trainer-a')''')
    db.exec_driver_sql('''INSERT INTO "TrainingBatch" VALUES
        (1, 'RUNNING'), (2, 'UPCOMING'), (1, 'COMPLETED'), (2, 'CANCELLED')''')
    db.exec_driver_sql('''INSERT INTO "TrainingProgram" VALUES (1, false), (2, false), (3, true)''')
    db.exec_driver_sql('''INSERT INTO "Enrollment" VALUES
        ('a', 1, 'ACTIVE', '2026-12-01', NULL), ('b', 1, 'COMPLETED', '2026-12-01', NULL),
        ('c', 2, 'CANCELLED', '2026-12-01', NULL)''')
    result = module.overview()
    assert result['trainer'] == {'metricsConfirmed': True, 'total': 3, 'active': 1, 'assigned': 1, 'unassigned': 2}
    assert result['batch'] == {'total': 4, 'ongoing': 1, 'upcoming': 1, 'completed': 1}
    assert result['course'] == {
        'total': 3, 'live': 2, 'running': 1, 'upcoming': 1,
        'active': 2, 'archived': 1, 'enrolled': 1,
    }


def test_program_only_assignments_do_not_count_as_assigned_trainers(db):
    db.exec_driver_sql('''INSERT INTO "TrainerProfile" VALUES
        ('trainer-a', true), ('trainer-b', true), ('trainer-blocked', true), ('other-role', true)''')
    db.exec_driver_sql('''INSERT INTO "TrainerProgramAssignment" VALUES ('trainer-a')''')
    db.exec_driver_sql('''INSERT INTO "TrainerBatchAssignment" VALUES
        ('trainer-b'), ('trainer-b'), ('other-role')''')
    result = module.overview()['trainer']
    assert result == {'metricsConfirmed': True, 'total': 3, 'active': 2, 'assigned': 1, 'unassigned': 2}


def test_course_counts_use_distinct_live_courses_with_matching_batches(db):
    db.exec_driver_sql('''INSERT INTO "TrainingProgram" VALUES
        (1, false), (2, false), (3, true), (4, false), (5, false)''')
    db.exec_driver_sql('''INSERT INTO "TrainingBatch" VALUES
        (1, 'RUNNING'), (1, 'RUNNING'), (1, 'UPCOMING'),
        (2, 'UPCOMING'), (2, 'UPCOMING'),
        (3, 'RUNNING'), (3, 'UPCOMING'),
        (4, 'COMPLETED'), (4, 'CANCELLED')''')
    result = module.overview()['course']
    assert result['total'] == 5
    assert result['live'] == 4
    assert result['running'] == 1
    assert result['upcoming'] == 2
