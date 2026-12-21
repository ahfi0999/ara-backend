from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app import admin_activity, assignment_warnings, trainer_admin, user_admin
from app.auth import Principal, authenticate
from app.main import app


def batch(identifier, start, end):
    return {'id': identifier, 'name': f'Batch {identifier}',
        'startDate': datetime.fromisoformat(start) if start else None,
        'endDate': datetime.fromisoformat(end) if end else None}


def test_date_overlap_checks_containment_boundaries_and_missing_dates():
    rows = [batch(1, '2026-10-01', '2026-10-20'), batch(2, '2026-10-10', '2026-10-11'),
        batch(3, '2026-10-20', '2026-10-30'), batch(4, '2026-11-01', '2026-11-30'),
        batch(5, None, None)]
    warnings = assignment_warnings.potential_overlaps(rows)
    assert len(warnings) == 3
    assert 'Batch 1 and Batch 2' in warnings[0]
    assert 'Batch 1 and Batch 3' in warnings[1]
    assert 'Dates are missing for: Batch 5' in warnings[2]
    assert assignment_warnings.potential_overlaps([]) == []


@pytest.mark.parametrize('data', [
    {'userId': 'u', 'role': 'admin', 'trainingBatchIds': [1]},
    {'userId': 'u', 'role': 'trainer', 'trainingBatchIds': [-1]},
    {'userId': 'u', 'role': 'trainer', 'trainingBatchIds': [True]},
])
def test_assignment_preview_rejects_invalid_input(data):
    with pytest.raises(ValueError):
        assignment_warnings.AssignmentPreview(**data)


def test_new_routes_require_administrator():
    paths = [('GET', '/api/lms/admin/user-activity?userId=u'),
        ('GET', '/api/lms/admin/dashboard-alerts'),
        ('POST', '/api/lms/admin/assignment-warnings')]
    with TestClient(app) as client:
        for method, path in paths:
            assert client.request(method, path).status_code == 401
        app.dependency_overrides[authenticate] = lambda: Principal(subject='student', permissions=frozenset())
        try:
            for method, path in paths:
                assert client.request(method, path).status_code == 403
        finally:
            app.dependency_overrides.clear()


def test_trainer_save_updates_only_contact_metadata_and_records_verified_actor(monkeypatch):
    monkeypatch.setattr(trainer_admin, 'management_get', lambda path, params:
        [{'name': 'trainer'}] if path.endswith('/roles') else {'name': 'Example', 'email': 'example@test.test'})
    patch = Mock()
    monkeypatch.setattr(trainer_admin, 'management_patch', patch)
    statements = []
    class DB:
        def execute(self, sql, values):
            statements.append((sql, values))
            return SimpleNamespace(fetchall=lambda: [{'id': 1}], fetchone=lambda: {'active': False})
    @contextmanager
    def connection():
        yield DB()
    monkeypatch.setattr(trainer_admin, 'lms_connection', connection)
    trainer_admin.save_trainer(trainer_admin.TrainerProfileInput(
        userId='trainer', phone=' 123 ', address=' Test address ',
        trainingProgramIds=[1], trainingBatchIds=[1]), Principal(subject='verified-admin', permissions=frozenset()))
    patch.assert_called_once_with('users/trainer', {'user_metadata': {'phoneNumber': '123', 'address': 'Test address'}})
    audit = next(values for sql, values in statements if 'INSERT INTO "TraineeAccessAudit"' in sql)
    assert audit[:2] == ('trainer', 'verified-admin')
    assert 'Test address' not in audit[3]
    assert 'previousActive' in audit[3]


def test_contact_clear_and_validation():
    assert trainer_admin.contact_details({'phone_number': 'old', 'user_metadata': {'phoneNumber': ''}})['phone'] == ''
    with pytest.raises(ValueError):
        trainer_admin.TrainerProfileInput(userId='trainer', address='x' * 1001)
    with pytest.raises(ValueError):
        user_admin.CreateBody(email='a@example.test', name='A', password='fixture-only-password',
            roleId='trainer', phone='x' * 41)


def test_activity_paginates_without_exposing_other_users(monkeypatch):
    calls = []
    @contextmanager
    def connection():
        def execute(sql, params):
            calls.append((sql, params))
            return SimpleNamespace(fetchall=lambda: [{'id': i} for i in range(50, 19, -1)])
        yield SimpleNamespace(execute=execute)
    monkeypatch.setattr(admin_activity, 'lms_connection', connection)
    result = admin_activity.user_activity('target', 51)
    assert len(result['items']) == 30 and result['nextCursor'] == 21
    assert calls[0][1] == ('target', 51, 51)
    assert 'a."userId"=%s' in calls[0][0]
