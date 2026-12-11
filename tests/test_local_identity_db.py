"""Our own sign-in against a real PostgreSQL database (opt-in: LOCAL_IDENTITY_DB_TESTS=1).

Needs the tables from migrations/20261130_local_identity.sql in LMS_DATABASE_URL. Creates one
throwaway account and deletes it afterwards. Emails are captured to a temporary folder.
"""
import os
import re
import secrets

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import account_emails, identity_admin, identity_local, mail_transport, two_step
from app.config import Settings
from app.database import lms_connection
from app.main import app

pytestmark = pytest.mark.skipif(os.getenv('LOCAL_IDENTITY_DB_TESTS') != '1', reason='Opt-in PostgreSQL test')


@pytest.fixture
def env(monkeypatch, tmp_path):
    settings = Settings(auth_jwt_secret='db-test-secret-' + secrets.token_hex(16),
                        app_base_url='http://lms.test', email_capture_dir=str(tmp_path))
    for module in (identity_local, account_emails, mail_transport, two_step):
        monkeypatch.setattr(module, 'get_settings', lambda: settings)
    monkeypatch.setattr(identity_admin, 'directory_changed', lambda: None)
    email = f'db-test-{secrets.token_hex(4)}@fiona.test'
    state = {'email': email, 'emails': tmp_path, 'user_id': None, 'http': TestClient(app)}
    yield state
    if state['user_id']:
        identity_local.write('DELETE', f"users/{state['user_id']}")
    with lms_connection() as db:
        db.execute('DELETE FROM "AuthThrottle" WHERE key LIKE %s OR key LIKE %s OR key LIKE %s',
                   ('%' + email, '%:testclient', 'two-step-%:local|%'))


def last_email(folder):
    files = sorted(folder.glob('*.eml'), key=lambda f: f.stat().st_mtime)
    raw = files[-1].read_text(encoding='utf-8')
    token = re.search(r'#token=([A-Za-z0-9_\-.]+)', raw)
    return re.search(r'^Subject: (.*)$', raw, re.M)[1], token[1] if token else None


def test_full_sign_in_flow(env):
    http, email = env['http'], env['email']
    roles = {r['name']: r['id'] for r in identity_admin.management_list('roles')}
    user = identity_admin.management_write('POST', 'users', {'email': email, 'password': 'First-pass-123',
                                                             'name': 'Db Test', 'email_verified': True})
    env['user_id'] = user_id = user['user_id']
    with pytest.raises(HTTPException) as duplicate:
        identity_admin.management_write('POST', 'users', {'email': email.upper(), 'password': 'First-pass-123'})
    assert duplicate.value.status_code == 409
    identity_admin.management_write('POST', f'users/{user_id}/roles', {'roles': [roles['trainee']]})
    assert [r['name'] for r in identity_admin.management_list(f'users/{user_id}/roles')] == ['trainee']
    assert user_id in {u['user_id'] for u in identity_admin.trainee_users()}

    login = http.post('/api/auth/login', json={'email': email, 'password': 'First-pass-123'})
    assert login.status_code == 200
    first = login.json()
    me = http.get('/api/me', headers={'Authorization': 'Bearer ' + first['accessToken']}).json()
    assert me['sub'] == user_id and 'read:my-training' in me['permissions']
    assert http.post('/api/auth/refresh', json={'sessionToken': first['sessionToken']}).status_code == 200
    assert http.post('/api/auth/login', json={'email': email, 'password': 'wrong-password'}).status_code == 401

    assert http.post('/api/auth/password/forgot', json={'email': email}).status_code == 202
    subject, token = last_email(env['emails'])
    assert subject == 'Reset your ARA Solutions password' and token
    assert http.post('/api/auth/password/link-info', json={'token': token}).json()['purpose'] == 'password_reset'
    reset = http.post('/api/auth/password/set', json={'token': token, 'password': 'Second-pass-456'})
    assert reset.status_code == 200
    assert http.post('/api/auth/password/set', json={'token': token, 'password': 'Third-pass-789'}).status_code == 400
    assert http.post('/api/auth/refresh', json={'sessionToken': first['sessionToken']}).status_code == 401
    assert last_email(env['emails'])[0] == 'Your ARA Solutions password was changed'

    second = reset.json()
    other = http.post('/api/auth/login', json={'email': email, 'password': 'Second-pass-456'}).json()
    changed = http.post('/api/auth/password/change', json={'currentPassword': 'Second-pass-456',
                                                           'newPassword': 'Third-pass-789'},
                        headers={'Authorization': 'Bearer ' + second['accessToken']})
    assert changed.status_code == 204
    assert http.post('/api/auth/refresh', json={'sessionToken': second['sessionToken']}).status_code == 200
    assert http.post('/api/auth/refresh', json={'sessionToken': other['sessionToken']}).status_code == 401

    identity_admin.management_patch(f'users/{user_id}', {'blocked': True})
    assert http.post('/api/auth/refresh', json={'sessionToken': second['sessionToken']}).status_code == 401
    assert http.post('/api/auth/login', json={'email': email, 'password': 'Third-pass-789'}).status_code == 403
    identity_admin.management_patch(f'users/{user_id}', {'blocked': False})

    with lms_connection() as db:
        db.execute('DELETE FROM "AuthThrottle" WHERE key LIKE %s', ('%' + email,))
    for _ in range(5):
        http.post('/api/auth/login', json={'email': email, 'password': 'nope-nope-nope'})
    assert http.post('/api/auth/login', json={'email': email, 'password': 'Third-pass-789'}).status_code == 429

    ticket = identity_admin.management_write('POST', 'tickets/password-change', {'user_id': user_id})['ticket']
    assert ticket.startswith('http://lms.test/set-password#token=')
    identity_admin.management_write('DELETE', f'users/{user_id}')
    env['user_id'] = None
    with pytest.raises(HTTPException):
        identity_admin.management_get(f'users/{user_id}', {})


def test_two_step_sign_in(env):
    http, email = env['http'], env['email']
    roles = {r['name']: r['id'] for r in identity_admin.management_list('roles')}
    user = identity_admin.management_write('POST', 'users', {'email': email, 'password': 'First-pass-123',
                                                             'name': 'Two Step', 'email_verified': True})
    env['user_id'] = user_id = user['user_id']
    identity_admin.management_write('POST', f'users/{user_id}/roles', {'roles': [roles['trainee']]})

    def code(secret, ahead=0):
        return two_step.totp(secret.replace(' ', ''), two_step.current_step() + ahead)

    # Trainees can sign in with only a password, and turn 2-step login on themselves.
    first = http.post('/api/auth/login', json={'email': email, 'password': 'First-pass-123'}).json()
    bearer = {'Authorization': 'Bearer ' + first['accessToken']}
    assert http.get('/api/auth/two-step', headers=bearer).json() == {'enabled': False, 'required': False, 'backupCodesLeft': 0}
    secret = http.post('/api/auth/two-step/setup', headers=bearer).json()['secret']
    assert http.post('/api/auth/two-step/enable', json={'code': '000000'}, headers=bearer).status_code == 400
    enabled = http.post('/api/auth/two-step/enable', json={'code': code(secret)}, headers=bearer).json()
    backup = enabled['backupCodes']
    assert enabled['enabled'] and len(backup) == 10
    assert identity_admin.management_get(f'users/{user_id}', {})['multifactor'] == ['totp']

    # The password alone no longer starts a session.
    step = http.post('/api/auth/login', json={'email': email, 'password': 'First-pass-123'}).json()
    assert step['twoStep'] == 'code' and 'accessToken' not in step
    assert http.post('/api/auth/login/two-step', json={'challenge': step['challenge'], 'code': '123456'}).status_code == 401
    signed_in = http.post('/api/auth/login/two-step', json={'challenge': step['challenge'], 'code': code(secret, 1)})
    assert signed_in.status_code == 200 and signed_in.json()['sessionToken']
    # The same code cannot be used again, a backup code works once, and a setup challenge is refused here.
    assert http.post('/api/auth/login/two-step', json={'challenge': step['challenge'], 'code': code(secret, 1)}).status_code == 401
    with_backup = http.post('/api/auth/login/two-step', json={'challenge': step['challenge'], 'code': backup[0]}).json()
    assert with_backup['backupCodesLeft'] == 9
    assert http.post('/api/auth/login/two-step', json={'challenge': step['challenge'], 'code': backup[0]}).status_code == 401
    assert http.post('/api/auth/login/two-step/setup', json={'challenge': step['challenge']}).status_code == 401

    # A password reset link does not skip the code.
    assert http.post('/api/auth/password/forgot', json={'email': email}).status_code == 202
    _, token = last_email(env['emails'])
    after_reset = http.post('/api/auth/password/set', json={'token': token, 'password': 'Second-pass-456'}).json()
    assert after_reset['twoStep'] == 'code' and 'accessToken' not in after_reset

    # Admins must use it: after a reset (lost phone) the next sign-in sets it up again.
    identity_admin.management_write('POST', f'users/{user_id}/roles', {'roles': [roles['admin']]})
    with pytest.raises(HTTPException):
        two_step.reset_by_admin(user_id, user_id)
    two_step.reset_by_admin('local|another-admin', user_id)
    assert http.post('/api/auth/refresh', json={'sessionToken': signed_in.json()['sessionToken']}).status_code == 401
    setup = http.post('/api/auth/login', json={'email': email, 'password': 'Second-pass-456'}).json()
    assert setup['twoStep'] == 'setup'
    assert http.post('/api/auth/login/two-step', json={'challenge': setup['challenge'], 'code': '123456'}).status_code == 401
    secret = http.post('/api/auth/login/two-step/setup', json={'challenge': setup['challenge']}).json()['secret']
    admin = http.post('/api/auth/login/two-step/enable', json={'challenge': setup['challenge'], 'code': code(secret)}).json()
    assert admin['sessionToken'] and len(admin['backupCodes']) == 10
    bearer = {'Authorization': 'Bearer ' + admin['accessToken']}
    assert http.get('/api/auth/two-step', headers=bearer).json() == {'enabled': True, 'required': True, 'backupCodesLeft': 10}
    off = {'password': 'Second-pass-456', 'code': code(secret, 1)}
    assert http.post('/api/auth/two-step/disable', json=off, headers=bearer).status_code == 409
    renewed = http.post('/api/auth/two-step/backup-codes', json={'code': code(secret, 1)}, headers=bearer).json()
    assert len(renewed['backupCodes']) == 10 and set(renewed['backupCodes']).isdisjoint(admin['backupCodes'])

    # Without the admin role it can be turned off, with the password and a code.
    identity_admin.management_write('DELETE', f'users/{user_id}/roles', {'roles': [roles['admin']]})
    assert http.post('/api/auth/two-step/disable', json={'password': 'wrong-password', 'code': renewed['backupCodes'][0]},
                     headers=bearer).status_code == 400
    assert http.post('/api/auth/two-step/disable', json={'password': 'Second-pass-456', 'code': renewed['backupCodes'][0]},
                     headers=bearer).json() == {'enabled': False}
    assert 'accessToken' in http.post('/api/auth/login', json={'email': email, 'password': 'Second-pass-456'}).json()
