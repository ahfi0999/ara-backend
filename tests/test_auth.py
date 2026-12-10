from datetime import datetime, timedelta, timezone
import jwt
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app import identity_local

SECRET = 'auth-test-secret-auth-test-secret-0123456789'


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(identity_local, 'get_settings', lambda: Settings(_env_file=None, auth_jwt_secret=SECRET))
    with TestClient(app) as http:
        yield http


def token(key=SECRET, **changes):
    now = datetime.now(timezone.utc)
    claims = dict(sub='auth0|test', sid='session-1', iss=identity_local.ISSUER, aud=identity_local.AUDIENCE,
                  iat=now, exp=now + timedelta(minutes=5), permissions=['read:courses'])
    claims.update(changes)
    return jwt.encode(claims, key, algorithm='HS256')


def test_private_routes_require_auth(client):
    http = client
    assert http.get('/api/me').status_code == 401
    assert http.get('/api/lms/admin/training-programs').status_code == 401
    assert http.get('/api/lms/admin/dashboard').status_code == 401
    assert http.get('/api/lms/admin/trainees').status_code == 401
    assert http.get('/api/lms/admin/home').status_code == 401
    assert http.get('/api/lms/trainee/dashboard').status_code == 401
    assert http.get('/api/lms/trainer/overview').status_code == 401
    assert http.get('/api/lms/admin/trainers').status_code == 401
    assert http.get('/api/lms/admin/trainer-setup').status_code == 401
    assert http.get('/api/lms/reports').status_code == 401
    assert http.get('/api/lms/me/profile').status_code == 401
    assert http.get('/api/lms/training-programs/1/content').status_code == 401
    assert http.get('/api/lms/training-programs/1/admin-content').status_code == 401
    assert http.post('/api/lms/trainee/identity', json={'name': 'Test', 'email': ''}).status_code == 401
    assert http.get('/health/live').status_code == 200


def test_valid_token_and_legacy_permissions(client):
    response = client.get('/api/me', headers={'Authorization': 'Bearer ' + token()})
    assert response.status_code == 200
    assert response.json()['permissions'] == ['read:training-programs']
    assert response.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('changes', [dict(aud='other'), dict(iss='https://attacker.example/'), dict(exp=0)])
def test_invalid_claims_denied(client, changes):
    assert client.get('/api/me', headers={'Authorization': 'Bearer ' + token(**changes)}).status_code == 401


def test_forged_signature_denied(client):
    forged = token(key='some-other-secret-some-other-secret-0123')
    assert client.get('/api/me', headers={'Authorization': 'Bearer ' + forged}).status_code == 401


def test_fresh_token_with_small_clock_difference(client):
    issued = datetime.now(timezone.utc) + timedelta(seconds=2)
    response = client.get('/api/me', headers={'Authorization': 'Bearer ' + token(iat=issued, nbf=issued)})
    assert response.status_code == 200


@pytest.mark.parametrize('claim,offset', [('iat', 30), ('nbf', 30), ('exp', -30)])
def test_token_outside_clock_tolerance_is_denied(client, claim, offset):
    value = datetime.now(timezone.utc) + timedelta(seconds=offset)
    response = client.get('/api/me', headers={'Authorization': 'Bearer ' + token(**{claim: value})})
    assert response.status_code == 401


def test_non_admin_cannot_list_admin_programs(client):
    for path in ['training-programs', 'dashboard', 'trainees', 'home', 'trainers', 'trainer-setup']:
        response = client.get('/api/lms/admin/' + path, headers={'Authorization': 'Bearer ' + token()})
        assert response.status_code == 403
