"""Our own sign-in: pieces that need no database.
The full flow against PostgreSQL is in test_local_identity_db.py (opt-in)."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import account_emails, identity_local
from app.config import Settings
from app.main import app

SECRET = 'unit-test-secret-unit-test-secret-0123456789'


def settings(**changes):
    values = dict(auth_jwt_secret=SECRET, app_base_url='https://lms.example.com')
    return Settings(_env_file=None, **{**values, **changes})


@pytest.fixture
def local(monkeypatch):
    for module in (identity_local, account_emails):
        monkeypatch.setattr(module, 'get_settings', lambda: settings())
    with TestClient(app) as http:
        yield http


def access(key=SECRET, **changes):
    now = datetime.now(timezone.utc)
    claims = dict(sub='auth0|learner', sid='s1', permissions=['read:courses', 'read:my-training'], iat=now,
                  exp=now + timedelta(minutes=5), iss=identity_local.ISSUER, aud=identity_local.AUDIENCE)
    claims.update(changes)
    return jwt.encode(claims, key, algorithm='HS256')


def test_password_hash_round_trip():
    encoded = identity_local.hash_password('correct horse battery')
    assert encoded.startswith('pbkdf2_sha256$600000$')
    assert 'correct horse' not in encoded
    assert identity_local.verify_password('correct horse battery', encoded)
    assert not identity_local.verify_password('correct horse battery!', encoded)
    assert not identity_local.verify_password('anything', None)
    assert not identity_local.verify_password('anything', 'md5$1$salt$abc')
    assert not identity_local.verify_password('anything', 'garbage')
    assert identity_local.hash_password('same') != identity_local.hash_password('same')  # salted


@pytest.mark.parametrize('password', ['short', ' ' * 10, 'x' * 129, None])
def test_password_rules_reject(password):
    with pytest.raises(HTTPException) as error:
        identity_local.check_password_rules(password)
    assert error.value.status_code == 400


def test_directory_queries_match_what_the_lms_sends():
    where, args, order = identity_local._users_query({'q': 'user_id:("auth0|a" OR "local|b")', 'sort': 'user_id:1'})
    assert where == 'WHERE id = ANY(%s)' and args == [['auth0|a', 'local|b']] and order.startswith('id ASC')
    where, args, _ = identity_local._users_query({'q': 'blocked:true'})
    assert where == 'WHERE blocked = %s' and args == [True]
    where, _, order = identity_local._users_query({'sort': 'created_at:-1'})
    assert where == '' and order.startswith('"createdAt" DESC')
    with pytest.raises(HTTPException):
        identity_local._users_query({'q': 'email:*@example.com'})


def test_metadata_merge_keeps_unrelated_keys():
    assert identity_local._merge({'phone': '1', 'address': 'x'}, {'address': None, 'city': 'y'}) == {'phone': '1', 'city': 'y'}


def test_pages_and_totals():
    rows = list(range(130))
    assert identity_local._page(rows, {'page': 1, 'per_page': 100}, 'users') == list(range(100, 130))
    totals = identity_local._page(rows, {'per_page': 10, 'include_totals': 'true'}, 'users')
    assert totals['total'] == 130 and totals['users'] == list(range(10))
    assert identity_local._only_fields([{'user_id': 'a', 'email': 'e', 'name': 'n'}], {'fields': 'user_id,email'}) == \
        [{'user_id': 'a', 'email': 'e'}]


def test_local_tokens_are_accepted_with_permissions(local):
    response = local.get('/api/me', headers={'Authorization': 'Bearer ' + access()})
    assert response.status_code == 200
    assert response.json() == {'sub': 'auth0|learner', 'permissions': ['read:my-training', 'read:training-programs']}


@pytest.mark.parametrize('changes', [dict(exp=0), dict(aud='other'), dict(iss='https://tenant.auth0.com/'),
                                     dict(key='another-secret-another-secret-another-1')])
def test_bad_local_tokens_are_refused(local, changes):
    assert local.get('/api/me', headers={'Authorization': 'Bearer ' + access(**changes)}).status_code == 401


def test_token_without_session_id_is_refused(local):
    now = datetime.now(timezone.utc)
    token = jwt.encode(dict(sub='x', iat=now, exp=now + timedelta(minutes=5), iss=identity_local.ISSUER,
                            aud=identity_local.AUDIENCE), SECRET, algorithm='HS256')
    assert local.get('/api/me', headers={'Authorization': 'Bearer ' + token}).status_code == 401


def test_short_secret_means_not_configured(monkeypatch):
    monkeypatch.setattr(identity_local, 'get_settings', lambda: settings(auth_jwt_secret='too-short'))
    with pytest.raises(HTTPException) as error:
        identity_local.secret()
    assert error.value.status_code == 503


def test_login_validation_never_echoes_the_password(local):
    response = local.post('/api/auth/login', json={'email': 'a@b.co', 'password': 'secret-value', 'extra': 1})
    assert response.status_code == 422
    assert 'secret-value' not in response.text


def test_link_fingerprint_changes_with_the_password():
    row = {'id': 'u1', 'email': 'a@b.co', 'emailVerified': False, 'passwordHash': 'h1', 'tokenVersion': 1}
    reset = identity_local._fingerprint(row, 'password_reset')
    assert reset != identity_local._fingerprint({**row, 'passwordHash': 'h2'}, 'password_reset')
    assert reset != identity_local._fingerprint({**row, 'tokenVersion': 2}, 'password_reset')
    verify = identity_local._fingerprint(row, 'verify_email')
    assert verify != identity_local._fingerprint({**row, 'emailVerified': True}, 'verify_email')
    assert verify == identity_local._fingerprint({**row, 'passwordHash': 'other'}, 'verify_email')


def test_account_emails_escape_and_link(monkeypatch):
    monkeypatch.setattr(account_emails, 'get_settings', lambda: settings())
    row = {'name': '<b>Ravi</b> Kumar', 'email': 'ravi@example.com'}
    subject, page = account_emails.render('account_setup', row, 'https://lms.example.com/set-password#token=abc')
    assert subject == 'Set up your ARA Solutions account'
    assert '<b>Ravi</b>' not in page and '&lt;b&gt;Ravi&lt;/b&gt;' in page
    assert 'href="https://lms.example.com/set-password#token=abc"' in page
    assert 'https://lms.example.com/email/ara-logo.png' in page
    text = account_emails.plain_text(page)
    assert 'Set your password: https://lms.example.com/set-password#token=abc' in text
    for kind in ('password_reset', 'verify_email', 'password_changed'):
        subject, page = account_emails.render(kind, row, 'https://lms.example.com/x')
        assert subject and 'ravi@example.com' in page
