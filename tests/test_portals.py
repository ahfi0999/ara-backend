from fastapi.testclient import TestClient
import pytest
from app.main import app
from app.auth import authenticate, Principal
from app import portals


@pytest.mark.parametrize('path,permissions', [
    ('/trainer/overview', []),
    ('/trainer/overview', ['read:assigned-training']),
    ('/trainer/overview', ['read:assigned-progress']),
    ('/trainer/overview', ['read:my-training']),
    ('/trainee/dashboard', ['read:assigned-training', 'read:assigned-progress']),
])
def test_portal_requires_appropriate_permissions(path, permissions, monkeypatch):
    def forbidden_query(subject):
        pytest.fail('Unauthorized request reached the database')
    monkeypatch.setattr(portals, 'trainer_overview', forbidden_query)
    monkeypatch.setattr(portals, 'trainee_dashboard', forbidden_query)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='user-one', permissions=frozenset(permissions))
    try:
        with TestClient(app) as client:
            assert client.get('/api/lms' + path).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize('path,handler,permissions', [
    ('/trainer/overview', 'trainer_overview', ['read:assigned-training', 'read:assigned-progress']),
    ('/trainee/dashboard', 'trainee_dashboard', ['read:my-training']),
])
def test_scope_comes_from_token_not_request(path, handler, permissions, monkeypatch):
    subjects = []
    def query(subject):
        subjects.append(subject)
        return {'ok': True}
    monkeypatch.setattr(portals, handler, query)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='verified-user', permissions=frozenset(permissions))
    try:
        with TestClient(app) as client:
            response = client.get('/api/lms' + path + '?userId=another-user&trainerId=another-user')
            assert response.status_code == 200
            assert subjects == ['verified-user']
    finally:
        app.dependency_overrides.clear()
