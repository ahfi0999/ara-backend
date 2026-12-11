"""2-step login with an authenticator app (IDENTITY_PROVIDER=local), modeled on Hirava's.

After a right password, an account with 2-step login on gets a short-lived challenge instead of a
session. The session starts once the 6-digit code from the app (TOTP, RFC 6238: SHA-1, 6 digits,
30 seconds) or one of the account's backup codes is entered. Accounts whose role requires it
(AUTH_TWO_STEP_ROLES, default admin) and have not set it up yet do the setup inside the sign-in,
and their older sessions end at the next renewal. A password link (reset or new account) does not
skip the code.

The authenticator secret is encrypted at rest, backup codes are kept only as SHA-256 hashes, and
the last accepted 30-second step is stored so a code cannot be used twice. Wrong codes count
toward the same lock as wrong passwords.
"""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

import jwt
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from . import identity_local as accounts
from .account_emails import BRAND
from .config import get_settings
from .database import lms_connection

CHALLENGE_AUDIENCE = 'fiona-lms-two-step'
CHALLENGE_SECONDS = 300
BACKUP_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'
OFF = {'mfaEnabled': False, 'mfaSecret': None, 'mfaBackupCodes': [], 'mfaLastStep': None}
EXPIRED = 'Your sign-in took too long. Enter your email and password again.'
WRONG_CODE = 'That code is not right. Enter the newest code from your app.'
SETUP_WRONG = 'That code did not match. Check that the time on your phone is right and enter the newest code.'
TOO_MANY = 'Too many attempts. Try again in a few minutes.'


# ---- Codes -------------------------------------------------------------------------------------

def _fernet():
    key = get_settings().auth_two_step_key or accounts.secret()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b'fiona-lms-two-step:' + key.encode()).digest()))


def seal(value):
    return _fernet().encrypt(value.encode()).decode()


def unseal(token):
    if not token:
        return ''
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ''


def totp(secret, step):
    key = base64.b32decode(secret + '=' * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack('>Q', step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def current_step():
    return int(time.time()) // 30


def backup_hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


def new_backup_codes():
    """Ten one-time codes: (as shown to the person, as stored)."""
    codes = [''.join(secrets.choice(BACKUP_ALPHABET) for _ in range(10)) for _ in range(10)]
    return [f'{c[:5]}-{c[5:]}' for c in codes], [backup_hash(c) for c in codes]


def check_code(row, code, secret=None, allow_backup=True):
    """('app' | 'backup', columns to save) when the code is right, else (None, {}).

    A 6-digit code is checked against the app (one step either side, for clock drift) and must be
    newer than the last one accepted. Anything else is tried as a backup code, which is used up."""
    value = ''.join(str(code or '').split()).lower()
    if value.isdigit() and len(value) == 6:
        secret = secret or unseal(row['mfaSecret'])
        if not secret:
            return None, {}
        last, now = row['mfaLastStep'], current_step()
        for step in (now - 1, now, now + 1):
            if (last is None or step > last) and hmac.compare_digest(totp(secret, step), value):
                return 'app', {'mfaLastStep': step}
        return None, {}
    if allow_backup:
        digest = backup_hash(value.replace('-', ''))
        codes = list(row['mfaBackupCodes'] or [])
        if digest in codes:
            codes.remove(digest)
            return 'backup', {'mfaBackupCodes': codes}
    return None, {}


def _save(db, user_id, changes):
    if not changes:
        return
    assignments = ','.join(f'"{c}"=%s' + ('::jsonb' if c == 'mfaBackupCodes' else '') for c in changes)
    values = [json.dumps(v) if c == 'mfaBackupCodes' else v for c, v in changes.items()]
    db.execute(f'UPDATE "AuthUser" SET {assignments},"updatedAt"=now() WHERE id=%s', (*values, user_id))


def _new_secret(db, row):
    """A new (not yet active) authenticator secret for the account, with its QR code."""
    import segno
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')
    _save(db, row['id'], {'mfaSecret': seal(secret), 'mfaLastStep': None})
    uri = (f"otpauth://totp/{quote(BRAND + ':' + row['email'])}?secret={secret}&issuer={quote(BRAND)}"
           '&algorithm=SHA1&digits=6&period=30')
    qr = segno.make_qr(uri, error='m').svg_data_uri(scale=5, border=2, dark='#111322')
    return {'secret': ' '.join(secret[i:i + 4] for i in range(0, len(secret), 4)), 'qr': qr}


# ---- Who must use it ---------------------------------------------------------------------------

def required_roles():
    return [r.strip().lower() for r in get_settings().auth_two_step_roles.split(',') if r.strip()]


def is_required(db, user_id):
    roles = required_roles()
    return bool(roles) and bool(db.execute('''SELECT 1 FROM "AuthUserRole" ur JOIN "AuthRole" r ON r.id=ur."roleId"
        WHERE ur."userId"=%s AND lower(r.name)=ANY(%s) LIMIT 1''', (user_id, roles)).fetchone())


# ---- Sign-in -----------------------------------------------------------------------------------

def _challenge(row, setup):
    issued = accounts.now()
    return jwt.encode({'sub': row['id'], 'ver': row['tokenVersion'], 'fp': accounts._fingerprint(row, 'password_reset'),
                       'setup': setup, 'iat': issued, 'exp': issued + timedelta(seconds=CHALLENGE_SECONDS),
                       'iss': accounts.ISSUER, 'aud': CHALLENGE_AUDIENCE}, accounts.secret(), algorithm='HS256')


def after_password(db, row, user_agent='', ip=''):
    """A right password (or a password link): the session, or first the 2-step challenge."""
    if row['mfaEnabled']:
        return {'twoStep': 'code', 'challenge': _challenge(row, setup=False)}
    if is_required(db, row['id']):
        return {'twoStep': 'setup', 'challenge': _challenge(row, setup=True)}
    return accounts.start_session(db, row, user_agent, ip)


def _challenged(db, token, setup, ip):
    """The account behind a sign-in challenge, locked for the update."""
    if accounts.throttled('two-step-ip:' + (ip or 'unknown'), 30, 600):
        raise HTTPException(429, TOO_MANY)
    expired = HTTPException(401, EXPIRED)
    try:
        claims = jwt.decode(token, accounts.secret(), algorithms=['HS256'], audience=CHALLENGE_AUDIENCE,
                            issuer=accounts.ISSUER, leeway=5, options={'require': ['exp', 'iat', 'sub', 'ver', 'fp']})
    except jwt.PyJWTError:
        raise expired from None
    if bool(claims.get('setup')) != setup:
        raise expired
    if accounts.throttled('two-step-user:' + str(claims['sub']), 10, 600):
        raise HTTPException(429, TOO_MANY)
    row = db.execute(f'SELECT {accounts.USER_COLUMNS} FROM "AuthUser" WHERE id=%s FOR UPDATE', (claims['sub'],)).fetchone()
    if (not row or row['blocked'] or row['tokenVersion'] != claims['ver']
            or not hmac.compare_digest(accounts._fingerprint(row, 'password_reset'), str(claims['fp']))):
        raise expired
    if row['lockedUntil'] and row['lockedUntil'] > accounts.now():
        raise HTTPException(429, TOO_MANY)
    return row


def sign_in_with_code(token, code, ip='', user_agent=''):
    with lms_connection() as db:
        row = _challenged(db, token, False, ip)
        if not row['mfaEnabled']:
            raise HTTPException(401, EXPIRED)
        used, changes = check_code(row, code)
        if used:
            _save(db, row['id'], changes)
            session = accounts.start_session(db, row, user_agent, ip)
            return {**session, 'backupCodesLeft': len(changes['mfaBackupCodes']) if used == 'backup' else None}
        accounts.record_failure(db, row['id'])
    raise HTTPException(401, WRONG_CODE)  # after the block, so the failure is saved


def start_setup_at_sign_in(token, ip=''):
    with lms_connection() as db:
        row = _challenged(db, token, True, ip)
        if row['mfaEnabled']:
            raise HTTPException(409, '2-step login is already on. Sign in again.')
        return _new_secret(db, row)


def finish_setup_at_sign_in(token, code, ip='', user_agent=''):
    with lms_connection() as db:
        row = _challenged(db, token, True, ip)
        used, changes = (None, {}) if row['mfaEnabled'] else check_code(row, code, allow_backup=False)
        if used:
            shown, hashes = new_backup_codes()
            _save(db, row['id'], {**changes, 'mfaEnabled': True, 'mfaBackupCodes': hashes})
            session = accounts.start_session(db, row, user_agent, ip)
            return {**session, 'backupCodes': shown}
        accounts.record_failure(db, row['id'])
    raise HTTPException(400, SETUP_WRONG)


# ---- The account's own settings ----------------------------------------------------------------

def status(user_id):
    with lms_connection() as db:
        row = accounts._user_row(db, user_id)
        return {'enabled': row['mfaEnabled'], 'required': is_required(db, user_id),
                'backupCodesLeft': len(row['mfaBackupCodes'] or []) if row['mfaEnabled'] else 0}


def start_setup(user_id):
    with lms_connection() as db:
        row = accounts._user_row(db, user_id, lock=True)
        if row['mfaEnabled']:
            raise HTTPException(409, '2-step login is already on. Turn it off first to connect a new phone.')
        return _new_secret(db, row)


def enable(user_id, session_id, code):
    with lms_connection() as db:
        row = accounts._user_row(db, user_id, lock=True)
        if row['mfaEnabled']:
            raise HTTPException(409, '2-step login is already on.')
        used, changes = check_code(row, code, allow_backup=False)
        if not used:
            raise HTTPException(400, SETUP_WRONG)
        shown, hashes = new_backup_codes()
        _save(db, user_id, {**changes, 'mfaEnabled': True, 'mfaBackupCodes': hashes})
        # Browsers that signed in with only the password are signed out; this one stays.
        accounts.revoke_sessions(db, user_id, keep=session_id)
    return {'enabled': True, 'backupCodes': shown}


def replace_backup_codes(user_id, code):
    with lms_connection() as db:
        row = accounts._user_row(db, user_id, lock=True)
        if not row['mfaEnabled']:
            raise HTTPException(409, '2-step login is off.')
        used, changes = check_code(row, code, allow_backup=False)
        if not used:
            raise HTTPException(400, 'Enter the current code from your authenticator app.')
        shown, hashes = new_backup_codes()
        _save(db, user_id, {**changes, 'mfaBackupCodes': hashes})
    return {'backupCodes': shown}


def disable(user_id, password, code):
    with lms_connection() as db:
        row = accounts._user_row(db, user_id, lock=True)
        if not row['mfaEnabled']:
            raise HTTPException(409, '2-step login is already off.')
        if is_required(db, user_id):
            raise HTTPException(409, '2-step login is required for your account and cannot be turned off.')
        used, _ = check_code(row, code)
        if not accounts.verify_password(password, row['passwordHash']) or not used:
            raise HTTPException(400, 'The password or the code is not right.')
        _save(db, user_id, OFF)
    return {'enabled': False}


def reset_by_admin(actor_id, user_id):
    """For a lost phone: 2-step login is turned off and the person is signed out everywhere. If
    their role requires it, they set it up again at their next sign-in."""
    if actor_id == user_id:
        raise HTTPException(409, 'Another administrator must reset your 2-step login.')
    with lms_connection() as db:
        row = accounts._user_row(db, user_id, lock=True)
        if not row['mfaEnabled'] and not row['mfaSecret']:
            raise HTTPException(409, '2-step login is not on for this account.')
        _save(db, user_id, {**OFF, 'tokenVersion': row['tokenVersion'] + 1})
        accounts.revoke_sessions(db, user_id)
