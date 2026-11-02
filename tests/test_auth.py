from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from app.main import app
from app.config import get_settings, Settings
from app import auth

@pytest.fixture
def client(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(auth, 'get_settings', lambda: Settings(_env_file=None, auth0_issuer='https://test.auth0.com/', auth0_audience='fiona-api'))
    monkeypatch.setattr(auth, 'jwks_client', lambda issuer: SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=key.public_key())))
    with TestClient(app) as http:
        yield http, key

def token(key, **changes):
    now = datetime.now(timezone.utc)
    claims = dict(sub='auth0|test', iss='https://test.auth0.com/', aud='fiona-api', iat=now, exp=now + timedelta(minutes=5), permissions=['read:courses'])
    claims.update(changes)
    return jwt.encode(claims, key, algorithm='RS256')

def test_private_routes_require_auth(client):
    http, _ = client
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
    http, key = client
    response = http.get('/api/me', headers={'Authorization': 'Bearer ' + token(key)})
    assert response.status_code == 200
    assert response.json()['permissions'] == ['read:training-programs']
    assert response.headers['cache-control'] == 'no-store'

@pytest.mark.parametrize('changes', [dict(aud='other'), dict(iss='https://attacker.example/'), dict(exp=0)])
def test_invalid_claims_denied(client, changes):
    http, key = client
    assert http.get('/api/me', headers={'Authorization': 'Bearer ' + token(key, **changes)}).status_code == 401

def test_forged_signature_denied(client):
    http, _ = client
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert http.get('/api/me', headers={'Authorization': 'Bearer ' + token(other)}).status_code == 401


def test_fresh_token_with_small_clock_difference(client):
    http, key = client
    issued = datetime.now(timezone.utc) + timedelta(seconds=2)
    response = http.get('/api/me', headers={'Authorization': 'Bearer ' + token(key, iat=issued, nbf=issued)})
    assert response.status_code == 200


@pytest.mark.parametrize('claim,offset', [('iat', 30), ('nbf', 30), ('exp', -30)])
def test_token_outside_clock_tolerance_is_denied(client, claim, offset):
    http, key = client
    value = datetime.now(timezone.utc) + timedelta(seconds=offset)
    response = http.get('/api/me', headers={'Authorization': 'Bearer ' + token(key, **{claim: value})})
    assert response.status_code == 401

def test_non_admin_cannot_list_admin_programs(client):
    http, key = client
    for path in ['training-programs', 'dashboard', 'trainees', 'home', 'trainers', 'trainer-setup']:
        response = http.get('/api/lms/admin/' + path, headers={'Authorization': 'Bearer ' + token(key)})
        assert response.status_code == 403
