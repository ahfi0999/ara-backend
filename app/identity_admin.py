from threading import Lock
from time import monotonic
import httpx
from fastapi import HTTPException
from .config import get_settings

_token = ''
_expires = 0.0
_lock = Lock()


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


def management_get(path: str, params: dict):
    settings = get_settings()
    try:
        response = httpx.get(settings.auth0_issuer.rstrip('/') + '/api/v2/' + path,
            headers={'Authorization': 'Bearer ' + management_token()}, params=params, timeout=20)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Identity management temporarily unavailable') from None


def management_patch(path: str, body: dict):
    settings = get_settings()
    try:
        response = httpx.patch(settings.auth0_issuer.rstrip('/') + '/api/v2/' + path,
            headers={'Authorization': 'Bearer ' + management_token()}, json=body, timeout=20)
        if response.status_code in (400, 409):
            raise HTTPException(response.status_code, 'Profile update was not accepted. Check the email or contact support.')
        response.raise_for_status()
        from .user_directory import clear_identity_cache
        clear_identity_cache()
        return response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Identity management temporarily unavailable') from None


def management_write(method: str, path: str, body: dict | None = None):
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
