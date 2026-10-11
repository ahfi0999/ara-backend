from contextlib import contextmanager
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import admin_search, user_admin, user_directory
from app.auth import authenticate, Principal


@pytest.mark.parametrize('blocked,roles,facts,profile,expected', [
    (True, ['trainee'], {'active': True}, False, 'Blocked'),
    (False, ['trainee'], {}, False, 'Inactive'),
    (False, ['trainee'], {'active': True, 'total': 2, 'completed': 1}, False, 'Active'),
    (False, ['trainee'], {'active': False, 'total': 2, 'completed': 2}, False, 'Completed'),
    (False, ['trainee'], {'active': False, 'total': 2, 'completed': 1}, False, 'Inactive'),
    (True, ['trainer'], {}, True, 'Blocked'),
    (False, ['trainer'], {}, True, 'Active'),
    (False, ['trainer'], {}, False, 'Inactive'),
    (False, ['admin'], {}, False, 'Active'),
])
def test_status_precedence(blocked, roles, facts, profile, expected):
    assert user_directory.account_status(blocked, roles, facts, profile) == expected


def rows():
    return [dict(id=str(i), name=f'Name {i}', email=f'{i}@example.test', traineeId=f'FSI{i}',
        roles=[{'roleName': 'trainee' if i < 30 else 'trainer'}], status='Blocked' if i % 2 else 'Completed') for i in range(60)]


def test_filters_before_pagination(monkeypatch):
    monkeypatch.setattr(user_admin, 'directory', lambda: (rows(), []))
    result = user_admin.users(page=0, search='', role='trainee', status='Completed')
    assert result['total'] == 15
    assert len(result['users']) == 15
    result = user_admin.users(page=1, search='', role='', status='Blocked')
    assert result['total'] == 30
    assert len(result['users']) == 5
    assert user_directory.filter_users(rows(), ' fsi12 ')[0]['id'] == '12'
    assert user_directory.filter_users(rows(), '%') == []


def test_identity_pagination_and_limit(monkeypatch):
    calls = []
    def get(path, params):
        calls.append(params['page'])
        return {'total': 101, 'users': [{'user_id': str(i)} for i in range(100 if params['page'] == 0 else 1)]}
    monkeypatch.setattr(user_directory, 'management_get', get)
    assert len(user_directory.identity_users()) == 101
    assert calls == [0, 1]
    monkeypatch.setattr(user_directory, 'management_get', lambda *args: {'total': 1001, 'users': []})
    with pytest.raises(HTTPException, match='Directory exceeds'):
        user_directory.identity_users()


def test_identity_snapshot_reused_and_invalidated(monkeypatch):
    user_directory.clear_identity_cache()
    calls = []
    monkeypatch.setattr(user_admin, 'roles_list', lambda: [])
    monkeypatch.setattr(user_directory, 'identity_users', lambda: calls.append(1) or [])
    try:
        user_directory.identity_snapshot()
        user_directory.identity_snapshot()
        assert len(calls) == 1
        user_directory.clear_identity_cache()
        user_directory.identity_snapshot()
        assert len(calls) == 2
    finally:
        user_directory.clear_identity_cache()


def test_identity_writes_invalidate_but_reads_do_not(monkeypatch):
    from app import identity_admin
    from types import SimpleNamespace
    import httpx
    calls = []
    response = httpx.Response(200, json={'user_id': 'test', 'identities': [
        {'connection': 'Test-Users'}]}, request=httpx.Request('GET', 'https://example.test'))
    monkeypatch.setattr(identity_admin, 'get_settings', lambda: SimpleNamespace(
        auth0_issuer='https://example.test', auth0_db_connection_name='Test-Users'))
    monkeypatch.setattr(identity_admin, 'management_token', lambda: 'test-only')
    monkeypatch.setattr(user_directory, 'clear_identity_cache', lambda: calls.append('invalidate'))
    monkeypatch.setattr(identity_admin._http, 'get', lambda *a, **kw: response)
    monkeypatch.setattr(identity_admin.httpx, 'patch', lambda *a, **kw: response)
    monkeypatch.setattr(identity_admin.httpx, 'request', lambda *a, **kw: response)
    identity_admin.management_get('users', {})
    assert calls == []
    identity_admin.management_patch('users/test', {})
    identity_admin.management_write('DELETE', 'users/test')
    assert calls == ['invalidate', 'invalidate']


def test_search_groups_limits_encoding_and_sql_parameters(monkeypatch):
    users = rows()
    users[0].update(id='auth0|a&b', name='Name & User')
    monkeypatch.setattr(admin_search, 'directory', lambda: (users, []))
    statements = []
    class DB:
        def execute(self, sql, params):
            statements.append((sql, params))
            self.batch = 'JOIN' in sql
            return self
        def fetchall(self):
            return [dict(id=4, name='Name batch', title='Name course', archived=False)]
    @contextmanager
    def connect():
        yield DB()
    monkeypatch.setattr(admin_search, 'lms_connection', connect)
    result = admin_search.search('Name', 2)
    assert set(result['groups']) == {'trainees', 'trainers', 'batches', 'courses'}
    assert result['hasMore']['trainees'] is True
    assert len(result['groups']['trainees']) == 2
    assert result['groups']['trainees'][0]['href'].endswith('auth0%7Ca%26b')
    assert result['groups']['batches'][0]['href'] == '/admin/batches?batchId=4'
    assert result['groups']['courses'][0]['href'] == '/admin/training-programs/4'
    admin_search.search("%_' OR 1=1", 2)
    assert statements[-1][1][0] == "%\\%\\_' OR 1=1%"
    assert "OR 1=1" not in statements[-1][0]


def test_search_authorization_and_validation(monkeypatch):
    app = FastAPI()
    app.include_router(admin_search.router)
    app.include_router(user_admin.router)
    client = TestClient(app)
    assert client.get('/api/lms/admin/search?q=test').status_code == 401
    app.dependency_overrides[authenticate] = lambda: Principal(subject='test', permissions=frozenset())
    assert client.get('/api/lms/admin/search?q=test').status_code == 403
    assert client.get('/api/lms/admin/batches').status_code == 403
    app.dependency_overrides[authenticate] = lambda: Principal(subject='test', permissions=frozenset({'admin:dashboards'}))
    assert client.get('/api/lms/admin/search?q=a').status_code == 422
    assert client.get('/api/lms/admin/search?q=' + 'a'*121).status_code == 422
    assert client.get('/api/lms/users/list-with-roles?status=unknown').status_code == 422
    monkeypatch.setattr(admin_search, 'directory', lambda: (_ for _ in ()).throw(HTTPException(503, 'Identity unavailable')))
    assert client.get('/api/lms/admin/search?q=test').status_code == 503
