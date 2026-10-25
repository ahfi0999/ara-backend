from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from app import enrollments
from app.auth import Principal


@pytest.fixture
def setup(monkeypatch):
    program = SimpleNamespace(id=1, archived=False, users=[])
    state = SimpleNamespace(program=program, enrollment=None, writes=[])
    class DB:
        def get(self, *args): return program
        def scalar(self, statement):
            return program if '"TrainingProgram"' in str(statement) else state.enrollment
        def add(self, row): state.writes.append(row)
        def execute(self, *args): state.writes.append(args)
    @contextmanager
    def connection(): yield DB()
    monkeypatch.setattr(enrollments, 'unit_of_work', connection)
    monkeypatch.setattr(enrollments, 'management_get', lambda *a: [{'user_id': 'test-trainee'}])
    monkeypatch.setattr(enrollments, 'trainee_identity', lambda uid: {'user_id': uid, 'name': 'Test'})
    return state


def enroll():
    return enrollments.bulk_enroll(1, ['test@example.com'], Principal(subject='admin', permissions={'admin:dashboards'}))


def test_staff_cannot_receive_course_access(setup, monkeypatch):
    def staff(uid): raise HTTPException(400, 'Select a trainee account, not a staff account')
    monkeypatch.setattr(enrollments, 'trainee_identity', staff)
    assert enroll()[0]['result'] == 'error'
    assert setup.writes == [] and setup.program.users == []


def test_ambiguous_identity_cannot_receive_access(setup, monkeypatch):
    monkeypatch.setattr(enrollments, 'management_get', lambda *a: [{'user_id': 'one'}, {'user_id': 'two'}])
    assert enroll()[0]['result'] == 'error'
    assert setup.writes == []


@pytest.mark.parametrize('status', ['ACTIVE', 'EXPIRED', 'CANCELLED', 'COMPLETED'])
def test_bulk_form_cannot_silently_renew_ended_access(setup, status):
    expiry = datetime.utcnow() - timedelta(days=1)
    setup.enrollment = SimpleNamespace(status=status, expiresAt=expiry)
    assert 'renewal' in enroll()[0]['message']
    assert setup.enrollment.expiresAt == expiry
    assert setup.enrollment.status == status
    assert setup.writes == [] and setup.program.users == []


def test_archived_course_cannot_receive_enrollments(setup):
    setup.program.archived = True
    assert 'archived' in enroll()[0]['message']
    assert setup.writes == []
