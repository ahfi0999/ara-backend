from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import user_admin


@pytest.fixture
def client():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def test_rejects_non_lms_role_without_mutation(client):
    with patch.object(user_admin, 'management_get', return_value={'name': 'unrelated-app-owner'}), \
         patch.object(user_admin, 'management_write') as write:
        assert client.post('/api/lms/users/assign-role', json={'userId': 'user', 'roleId': 'outside'}).status_code == 400
        write.assert_not_called()


def test_role_assignment_restores_previous_role_when_provider_fails(client):
    with patch.object(user_admin, 'management_get', side_effect=[{'name': 'trainer'}, {'name': 'User'}]), \
         patch.object(user_admin, 'management_list', return_value=[{'id': 'old', 'name': 'trainee'}, {'id': 'other-app', 'name': 'outside'}]), \
         patch.object(user_admin, 'management_write', side_effect=[None, HTTPException(503, 'Unavailable'), None]) as write:
        assert client.post('/api/lms/users/assign-role', json={'userId': 'user', 'roleId': 'new'}).status_code == 503
        assert [call.args for call in write.call_args_list] == [
            ('DELETE', 'users/user/roles', {'roles': ['old']}),
            ('POST', 'users/user/roles', {'roles': ['new']}),
            ('POST', 'users/user/roles', {'roles': ['old']})]


def test_invalid_password_not_reflected(client):
    response = client.post('/api/lms/users/create', json={'email': 'user@example.test', 'password': 'secret', 'name': 'User', 'roleId': 'trainee'})
    assert response.status_code == 422 and 'secret' not in response.text


def test_update_requires_a_change(client):
    response = client.patch('/api/lms/users/user', json={})
    assert response.status_code == 400


def test_update_rejects_short_password(client):
    response = client.patch('/api/lms/users/user', json={'password': 'secret'})
    assert response.status_code == 422 and 'secret' not in response.text


def test_admin_cannot_delete_self(client):
    with patch.object(user_admin, 'management_write') as write, patch.object(user_admin, 'remove_lms_profile') as remove:
        response = client.delete('/api/lms/users/admin')
        assert response.status_code == 400
        write.assert_not_called()
        remove.assert_not_called()


def test_trainee_cannot_manage_users(client):
    app.dependency_overrides[authenticate] = lambda: Principal(subject='learner', permissions=frozenset(['read:my-training']))
    with patch.object(user_admin, 'management_write') as write, patch.object(user_admin, 'management_patch') as update:
        assert client.get('/api/lms/users/roles').status_code == 403
        assert client.get('/api/lms/users/list-with-roles').status_code == 403
        assert client.post('/api/lms/users/block', json={'userId': 'admin', 'blocked': True}).status_code == 403
        assert client.post('/api/lms/users/assign-role', json={'userId': 'learner', 'roleId': 'admin'}).status_code == 403
        write.assert_not_called()
        update.assert_not_called()


def test_own_role_lookup_ignores_other_user_query(client):
    with patch.object(user_admin, 'management_list', return_value=[]) as read:
        assert client.get('/api/lms/users/rabc?userId=someone-else').status_code == 200
        assert all(call.args[0].startswith('users/admin/') for call in read.call_args_list)
