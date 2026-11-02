from contextlib import contextmanager
from fastapi.testclient import TestClient
import pytest
from app.main import app
from app.auth import authenticate, Principal
from app import program_actions


@pytest.fixture
def setup(monkeypatch):
    calls = []
    class Database:
        def execute(self, sql, params):
            calls.append((sql, params))
            return self
        def fetchone(self):
            return {'modulesOrder': [10, 20, 30]}
    @contextmanager
    def connection():
        yield Database()
    monkeypatch.setattr(program_actions, 'lms_connection', connection)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    try:
        with TestClient(app) as client:
            yield client, calls
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize('source', [-1, 0.5, '0'])
def test_invalid_positions_cannot_write(setup, source):
    client, calls = setup
    response = client.post('/api/lms/training-programs/module-order', json={
        'trainingProgramId': 1, 'source': source, 'destination': 1})
    assert response.status_code == 422
    assert calls == []


def test_out_of_range_cannot_write(setup):
    client, calls = setup
    assert client.post('/api/lms/training-programs/module-order', json={
        'trainingProgramId': 1, 'source': 0, 'destination': 3}).status_code == 400
    assert len(calls) == 1
    assert 'FOR UPDATE' in calls[0][0]


@pytest.mark.parametrize('source,destination,expected', [
    (0, 2, [20, 30, 10]), (2, 0, [30, 10, 20]), (1, 1, [10, 20, 30]),
])
def test_module_move_locks_and_preserves_relative_order(setup, source, destination, expected):
    client, calls = setup
    assert client.post('/api/lms/training-programs/module-order', json={
        'trainingProgramId': 5, 'source': source, 'destination': destination}).status_code == 200
    assert 'FOR UPDATE' in calls[0][0]
    assert calls[1][1] == (expected, 5)


def test_trainee_cannot_modify_programs(setup):
    client, calls = setup
    app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee', permissions=frozenset(['read:my-training']))
    assert client.patch('/api/lms/training-programs/1/archive').status_code == 403
    assert client.post('/api/lms/modules', json={'title': 'Denied', 'trainingProgramId': 1}).status_code == 403
    assert client.delete('/api/lms/modules/1').status_code == 403
    assert client.post('/api/lms/training-programs/module-order', json={
        'trainingProgramId': 1, 'source': 0, 'destination': 1}).status_code == 403
    assert calls == []
