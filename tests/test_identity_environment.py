from types import SimpleNamespace
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from app import identity_admin as identity


@pytest.fixture(autouse=True)
def settings():
    with patch.object(identity, 'get_settings', return_value=SimpleNamespace(
        auth0_db_connection_name='Fiona-QA-Users', auth0_audience='qa-api',
        auth0_issuer='https://tenant.test', auth0_management_client_id='qa-client')):
        identity._directory_cache.clear()
        yield


def user(uid, connection):
    return {'user_id': uid, 'identities': [{'connection': connection}]}


def test_search_scoped_before_pagination_and_totals():
    with patch.object(identity, '_management_get', return_value={'users': [], 'total': 0}) as get:
        identity.management_get('users', {'q': 'name:*test* OR email:*test*', 'page': 2, 'include_totals': 'true'})
        params = get.call_args.args[1]
        assert params['q'] == 'identities.connection:"Fiona-QA-Users" AND (name:*test* OR email:*test*)'
        assert params['page'] == 2 and params['include_totals'] == 'true'


def test_duplicate_email_selects_only_qa():
    qa = user('qa', 'Fiona-QA-Users')
    with patch.object(identity, '_management_get', return_value=[user('dev', 'Dev'), qa]):
        assert identity.management_get('users-by-email', {'email': 'same@example.test'}) == [qa]


@pytest.mark.parametrize('path', ['users/dev', 'users/dev/roles', 'users/dev/permissions'])
def test_foreign_user_reads_rejected(path):
    with patch.object(identity, '_management_get', return_value=user('dev', 'Dev')):
        with pytest.raises(HTTPException) as exc:
            identity.management_get(path, {})
        assert exc.value.status_code == 404


@pytest.mark.parametrize('path,body', [
    ('users/dev', {'blocked': True}),
    ('users/dev/roles', {'roles': ['admin']}),
    ('tickets/password-change', {'user_id': 'dev'}),
    ('jobs/verification-email', {'user_id': 'dev'}),
])
def test_foreign_user_mutations_never_sent(path, body):
    with patch.object(identity, '_management_get', return_value=user('dev', 'Dev')), \
         patch.object(identity.httpx, 'request') as send:
        with pytest.raises(HTTPException) as exc:
            identity.management_write('POST', path, body)
        assert exc.value.status_code == 404
        send.assert_not_called()


def test_foreign_profile_patch_never_sent():
    with patch.object(identity, '_management_get', return_value=user('dev', 'Dev')), \
         patch.object(identity.httpx, 'patch') as send:
        with pytest.raises(HTTPException):
            identity.management_patch('users/dev', {'blocked': True})
        send.assert_not_called()


def test_role_members_filtered_before_paging():
    def raw(path, params):
        if path == 'users':
            return [{'user_id': 'qa'}]
        return [{'user_id': 'dev'}, {'user_id': 'qa'}]
    with patch.object(identity, '_management_get', side_effect=raw):
        assert identity.management_get('roles/admin/users', {'page': 0, 'per_page': 1}) == [{'user_id': 'qa'}]
        assert identity.management_get('roles/admin/users', {'page': 1, 'per_page': 1}) == []


def test_permissions_only_current_api():
    with patch.object(identity, '_management_get', return_value=[
        {'permission_name': 'admin:dashboards', 'resource_server_identifier': 'qa-api'},
        {'permission_name': 'dev-only', 'resource_server_identifier': 'dev-api'}]):
        assert identity.management_get('roles/admin/permissions', {}) == [
            {'permission_name': 'admin:dashboards', 'resource_server_identifier': 'qa-api'}]


def test_create_in_foreign_connection_rejected():
    with patch.object(identity.httpx, 'request') as send:
        with pytest.raises(HTTPException):
            identity.management_write('POST', 'users', {'connection': 'Dev'})
        send.assert_not_called()


def test_directory_reads_coalesced_but_user_guards_remain_fresh():
    with patch.object(identity, '_management_get', return_value=[{'user_id': 'qa'}]) as get:
        identity._all_raw('roles/admin/users')
        identity._all_raw('roles/admin/users')
        assert get.call_count == 1
    with patch.object(identity, '_management_get', return_value=user('qa', 'Fiona-QA-Users')) as get:
        identity._environment_user('qa')
        identity._environment_user('qa')
        assert get.call_count == 2


def test_rate_limit_retry_is_bounded():
    import httpx
    request = httpx.Request('GET', 'https://tenant.test/api/v2/users')
    responses = [httpx.Response(429, headers={'Retry-After': '1'}, request=request),
                 httpx.Response(200, json=[], request=request)]
    with patch.object(identity, 'management_token', return_value='test'), \
         patch.object(identity._http, 'get', side_effect=responses) as get, \
         patch.object(identity, 'sleep') as wait:
        assert identity._management_get('users', {}) == []
        assert get.call_count == 2
        wait.assert_called_once_with(1)


@pytest.mark.parametrize('operation', ['patch', 'write'])
def test_successful_mutations_clear_both_directory_caches(operation):
    import httpx
    from app import user_directory

    identity._directory_cache['stale'] = (0, [])
    response = httpx.Response(200, json={'user_id': 'qa'}, request=httpx.Request(
        'PATCH', 'https://tenant.test/api/v2/users/qa'))
    with patch.object(identity, '_management_get', return_value=user('qa', 'Fiona-QA-Users')), \
         patch.object(identity, 'management_token', return_value='test'), \
         patch.object(identity.httpx, 'patch', return_value=response), \
         patch.object(identity.httpx, 'request', return_value=response), \
         patch.object(user_directory, 'clear_identity_cache') as clear:
        if operation == 'patch':
            identity.management_patch('users/qa', {'name': 'Updated'})
        else:
            identity.management_write('PATCH', 'users/qa', {'name': 'Updated'})
        assert identity._directory_cache == {}
        clear.assert_called_once_with()
