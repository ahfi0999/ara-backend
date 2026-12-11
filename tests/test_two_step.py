"""2-step login (app/two_step.py): pieces that need no database. The full sign-in with a code
runs against PostgreSQL in test_local_identity_db.py (opt-in)."""
import base64
from datetime import timedelta

import jwt
import pytest
from fastapi import HTTPException

from app import identity_local, two_step
from app.config import Settings

SECRET = 'unit-test-secret-unit-test-secret-0123456789'
# RFC 6238 appendix B: the SHA-1 key "12345678901234567890".
RFC_KEY = base64.b32encode(b'12345678901234567890').decode()


@pytest.fixture(autouse=True)
def local(monkeypatch):
    settings = Settings(_env_file=None, auth_jwt_secret=SECRET)
    for module in (identity_local, two_step):
        monkeypatch.setattr(module, 'get_settings', lambda: settings)


def row(**changes):
    return {'id': 'local|a', 'email': 'a@fiona.test', 'passwordHash': 'h', 'tokenVersion': 1, 'blocked': False,
            'mfaSecret': two_step.seal(RFC_KEY), 'mfaEnabled': True, 'mfaLastStep': None,
            'mfaBackupCodes': [], 'lockedUntil': None, **changes}


def test_totp_matches_the_rfc_vectors():
    # 8-digit results from RFC 6238; an authenticator app shows the last 6 digits.
    for seconds, expected in ((59, '94287082'), (1111111109, '07081804'), (1234567890, '89005924')):
        assert two_step.totp(RFC_KEY, seconds // 30) == expected[-6:]


def test_secret_is_encrypted_and_needs_the_key(monkeypatch):
    sealed = two_step.seal(RFC_KEY)
    assert RFC_KEY not in sealed and two_step.unseal(sealed) == RFC_KEY
    other = Settings(_env_file=None, auth_jwt_secret=SECRET, auth_two_step_key='x' * 40)
    monkeypatch.setattr(two_step, 'get_settings', lambda: other)
    assert two_step.unseal(sealed) == ''  # a different key cannot read it
    assert two_step.unseal(None) == ''


def test_app_code_works_once_and_allows_clock_drift(monkeypatch):
    monkeypatch.setattr(two_step, 'current_step', lambda: 1000)
    account = row()
    for step in (999, 1000, 1001):
        used, changes = two_step.check_code(account, two_step.totp(RFC_KEY, step))
        assert used == 'app' and changes == {'mfaLastStep': step}
    assert two_step.check_code(account, two_step.totp(RFC_KEY, 998)) == (None, {})  # too old
    assert two_step.check_code(account, ' ' + two_step.totp(RFC_KEY, 1000)[:3] + ' ' + two_step.totp(RFC_KEY, 1000)[3:])[0] == 'app'
    # The same step (or an older one) is refused once it was accepted.
    assert two_step.check_code(row(mfaLastStep=1000), two_step.totp(RFC_KEY, 1000)) == (None, {})
    assert two_step.check_code(row(mfaLastStep=1000), two_step.totp(RFC_KEY, 1001))[0] == 'app'
    assert two_step.check_code(row(mfaSecret=None), two_step.totp(RFC_KEY, 1000)) == (None, {})


def test_backup_codes_are_hashed_and_used_up():
    shown, stored = two_step.new_backup_codes()
    assert len(shown) == len(set(shown)) == 10 and all(len(c) == 11 and c[5] == '-' for c in shown)
    assert not set(shown) & set(stored)
    account = row(mfaBackupCodes=stored)
    used, changes = two_step.check_code(account, shown[3].upper())
    assert used == 'backup' and len(changes['mfaBackupCodes']) == 9
    assert two_step.check_code(row(mfaBackupCodes=changes['mfaBackupCodes']), shown[3]) == (None, {})
    assert two_step.check_code(account, shown[0], allow_backup=False) == (None, {})  # setup accepts app codes only
    assert two_step.check_code(account, 'not-a-code') == (None, {})


def test_challenge_is_bound_to_the_password_and_the_step():
    class Db:
        def __init__(self, record):
            self.record = record

        def execute(self, *_):
            return self

        def fetchone(self):
            return self.record

    account = row()
    original = identity_local.throttled
    identity_local.throttled = lambda *_: False
    try:
        token = two_step._challenge(account, setup=False)
        assert two_step._challenged(Db(account), token, False, '1.1.1.1')['id'] == account['id']
        for record, setup in ((account, True), ({**account, 'passwordHash': 'new'}, False),
                              ({**account, 'tokenVersion': 2}, False), ({**account, 'blocked': True}, False)):
            with pytest.raises(HTTPException) as error:
                two_step._challenged(Db(record), token, setup, '1.1.1.1')
            assert error.value.status_code == 401
        expired = jwt.encode({**jwt.decode(token, options={'verify_signature': False}),
                              'exp': identity_local.now() - timedelta(minutes=1)}, SECRET, algorithm='HS256')
        with pytest.raises(HTTPException):
            two_step._challenged(Db(account), expired, False, '1.1.1.1')
        # A sign-in challenge is not an access token, and the reverse.
        with pytest.raises(jwt.InvalidTokenError):
            identity_local.verify_access_token(token)
    finally:
        identity_local.throttled = original


def test_admins_must_use_it_by_default():
    assert two_step.required_roles() == ['admin']


def test_new_secret_gives_a_scannable_qr(monkeypatch):
    saved = {}
    monkeypatch.setattr(two_step, '_save', lambda db, user_id, changes: saved.update(changes))
    result = two_step._new_secret(None, row())
    assert result['qr'].startswith('data:image/svg+xml')
    secret = result['secret'].replace(' ', '')
    assert two_step.unseal(saved['mfaSecret']) == secret and saved['mfaLastStep'] is None
    assert len(base64.b32decode(secret + '=' * (-len(secret) % 8))) == 20
