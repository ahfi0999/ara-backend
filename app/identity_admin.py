import json
import re
from collections import OrderedDict
from urllib.parse import quote, unquote
from threading import Lock, RLock
from time import monotonic, sleep
import httpx
from fastapi import HTTPException
from .config import get_settings

_token = ''
_expires = 0.0
_lock = Lock()
_http = httpx.Client(timeout=20)
_directory_cache = OrderedDict()
_directory_lock = RLock()


def management_token():
    global _token, _expires
    settings = get_settings()
    if not settings.auth0_management_client_id or not settings.auth0_management_client_secret:
        raise HTTPException(503, 'Identity management is not configured')
    with _lock:
        if _token and monotonic() < _expires:
            return _token
        try:
            response = httpx.post(settings.auth0_issuer.rstrip('/') + '/oauth/token', json={
                'grant_type': 'client_credentials',
                'client_id': settings.auth0_management_client_id,
                'client_secret': settings.auth0_management_client_secret,
                'audience': settings.auth0_issuer.rstrip('/') + '/api/v2/',
            }, timeout=15)
            response.raise_for_status()
            result = response.json()
            _token = result['access_token']
            _expires = monotonic() + max(0, result.get('expires_in', 3600) - 60)
            return _token
        except (httpx.HTTPError, KeyError, ValueError):
            raise HTTPException(503, 'Identity management temporarily unavailable') from None


def _management_get(path: str, params: dict):
    settings = get_settings()
    try:
        for attempt in range(3):
            response = _http.get(settings.auth0_issuer.rstrip('/') + '/api/v2/' + path,
                headers={'Authorization': 'Bearer ' + management_token()}, params=params, timeout=20)
            if response.status_code != 429 or attempt == 2:
                break
            try:
                delay = float(response.headers.get('Retry-After', '1'))
            except ValueError:
                delay = 1
            sleep(min(3, max(1, delay)))
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Identity management temporarily unavailable') from None


def _connection():
    connection = get_settings().auth0_db_connection_name
    if not connection:
        raise HTTPException(503, 'Identity connection is not configured')
    return connection


def _belongs_to_environment(user):
    return any(i.get('connection') == _connection() for i in user.get('identities', []))


def _environment_user(user_id):
    user = _management_get('users/' + quote(user_id, safe=''), {})
    if not _belongs_to_environment(user):
        raise HTTPException(404, 'User not found')
    return user


def _all_raw(path, params=None):
    settings = get_settings()
    key = (settings.auth0_issuer, settings.auth0_management_client_id,
        settings.auth0_db_connection_name, settings.auth0_audience, path,
        json.dumps(params or {}, sort_keys=True))
    # Coalesce the roles and users panels' identical directory reads. This
    # cache never authorizes mutations; those always fetch a fresh user.
    with _directory_lock:
        cached = _directory_cache.get(key)
        if cached and monotonic() < cached[0]:
            return cached[1]
        rows = _all_raw_uncached(path, params)
        _directory_cache[key] = (monotonic() + 15, rows)
        _directory_cache.move_to_end(key)
        while len(_directory_cache) > 128:
            _directory_cache.popitem(last=False)
        return rows


def _all_raw_uncached(path, params=None):
    rows = []
    for page in range(1000):
        batch = _management_get(path, {**(params or {}), 'page': page, 'per_page': 100})
        if not isinstance(batch, list):
            raise HTTPException(503, 'Unexpected identity directory response')
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    raise HTTPException(503, 'Identity directory pagination limit exceeded')


def management_get(path: str, params: dict):
    """Scope the shared Auth0 directory to this backend's user connection."""
    if path == 'users':
        query = 'identities.connection:' + json.dumps(_connection())
        if params.get('q'):
            query += ' AND (' + params['q'] + ')'
        return _management_get(path, {**params, 'q': query, 'search_engine': 'v3'})
    if path == 'users-by-email':
        return [u for u in _management_get(path, params) if _belongs_to_environment(u)]
    if path == 'roles' and not params.get('name_filter'):
        start = int(params.get('page', 0)) * int(params.get('per_page', 100))
        return _all_raw(path)[start:start + int(params.get('per_page', 100))]
    match = re.fullmatch(r'users/([^/]+)(/.*)?', path)
    if match:
        user = _environment_user(unquote(match[1]))
        if not match[2]:
            return user
    if re.fullmatch(r'roles/[^/]+/users', path):
        # Role membership is tenant-wide. Filter before pagination so a page of
        # Dev users cannot hide QA users on a later page or inflate QA counts.
        directory = _all_raw('users', {'q': 'identities.connection:' + json.dumps(_connection()),
            'search_engine': 'v3', 'fields': 'user_id'})
        allowed = {u['user_id'] for u in directory}
        rows = [u for u in _all_raw(path) if u.get('user_id') in allowed]
        start = int(params.get('page', 0)) * int(params.get('per_page', 100))
        page = rows[start:start + int(params.get('per_page', 100))]
        if str(params.get('include_totals', '')).lower() == 'true':
            return {'users': page, 'total': len(rows), 'start': start, 'length': len(page)}
        return page
    if path.endswith('/permissions'):
        return [p for p in _all_raw(path) if p.get('resource_server_identifier') == get_settings().auth0_audience][
            int(params.get('page', 0)) * int(params.get('per_page', 100)):
            (int(params.get('page', 0)) + 1) * int(params.get('per_page', 100))]
    return _management_get(path, params)


def _guard_write(path, body):
    match = re.fullmatch(r'users/([^/]+)(/.*)?', path)
    if match:
        _environment_user(unquote(match[1]))
    if path == 'users' and (body or {}).get('connection') != _connection():
        raise HTTPException(400, 'Invalid user connection')
    if path in ('tickets/password-change', 'jobs/verification-email'):
        _environment_user((body or {}).get('user_id', ''))


def management_patch(path: str, body: dict):
    _guard_write(path, body)
    settings = get_settings()
    try:
        response = httpx.patch(settings.auth0_issuer.rstrip('/') + '/api/v2/' + path,
            headers={'Authorization': 'Bearer ' + management_token()}, json=body, timeout=20)
        if response.status_code in (400, 409):
            raise HTTPException(response.status_code, 'Profile update was not accepted. Check the email or contact support.')
        response.raise_for_status()
        with _directory_lock:
            _directory_cache.clear()
        from .user_directory import clear_identity_cache
        clear_identity_cache()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Identity management temporarily unavailable') from None


def management_write(method: str, path: str, body: dict | None = None):
    _guard_write(path, body)
    settings = get_settings()
    try:
        response = httpx.request(method, settings.auth0_issuer.rstrip('/') + '/api/v2/' + path,
            headers={'Authorization': 'Bearer ' + management_token()}, json=body, timeout=20)
        if response.status_code == 403:
            raise HTTPException(503, 'Auth0 Management API client lacks the required permission for this operation')
        if response.status_code == 404:
            raise HTTPException(404, 'Identity user was not found')
        if response.status_code in (400, 409):
            raise HTTPException(response.status_code, 'Identity update was not accepted. Check the account details and password policy.')
        response.raise_for_status()
        with _directory_lock:
            _directory_cache.clear()
        from .user_directory import clear_identity_cache
        clear_identity_cache()
        return response.json() if response.content else None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Identity management temporarily unavailable') from None


def management_list(path: str, params: dict | None = None):
    rows = []
    for page in range(1000):
        batch = management_get(path, {**(params or {}), 'page': page, 'per_page': 100})
        if not isinstance(batch, list):
            raise HTTPException(503, 'Unexpected identity directory response')
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    raise HTTPException(503, 'Identity directory pagination limit exceeded')


def trainee_users():
    roles = management_get('roles', {'name_filter': 'trainee'})
    role = next((r for r in roles if r.get('name') == 'trainee'), None)
    if not role:
        return []
    users = []
    for page in range(1000):
        batch = management_get(f"roles/{role['id']}/users", {'page': page, 'per_page': 100})
        users.extend(u for u in batch if u.get('user_id'))
        if len(batch) < 100:
            return users
    raise HTTPException(503, 'Identity directory pagination limit exceeded')
