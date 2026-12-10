"""Our own accounts, roles and sign-in sessions.

Everything lives in the LMS database (migrations/20261130_local_identity.sql).

`get`, `write` and `patch` answer the directory paths the LMS calls through
identity_admin.management_* (users, users-by-email, users/{id}/roles, roles/{id}/users, ...).
The shapes (user_id, email_verified, user_metadata, ...) are the ones the LMS was built on when
accounts lived with Auth0, so those modules did not need to change.

Sign-in: a password check starts a session. The browser keeps the session token in an httpOnly
cookie (set by the web app); the API is called with a short-lived access token (JWT, HS256) that
carries the account's permissions. Sessions end when unused for
the admin "session timeout" setting, after AUTH_SESSION_DAYS, on sign-out, or when the password
changes or the account is blocked.

Password links (account setup, reset, email verification) are signed, short-lived tokens. They
carry a fingerprint of the account's current password and session version, so a link stops
working once used, once the password changes, or once a newer reset signs the account out.

2-step login (app/two_step.py): when it is on, or the account's role requires it, a right
password gives a short challenge instead of a session, and the session starts after the code.
"""
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import jwt
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from .config import get_settings
from .database import lms_connection

logger = logging.getLogger(__name__)

ISSUER = 'fiona-lms'
AUDIENCE = 'fiona-lms-api'
LINK_AUDIENCE = 'fiona-lms-link'
RESOURCE_SERVER = {'resource_server_identifier': AUDIENCE, 'resource_server_name': 'ARA Solutions LMS'}
PBKDF2_ITERATIONS = 600_000
PASSWORD_MIN, PASSWORD_MAX = 8, 128
LINK_MINUTES = {'account_setup': 7 * 24 * 60, 'password_reset': 60, 'verify_email': 3 * 24 * 60}
LOCK_AFTER, LOCK_MINUTES = 5, 5
EMAIL = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')
USER_COLUMNS = ('id,email,"emailVerified",name,nickname,picture,"phoneNumber","userMetadata","appMetadata",'
                '"passwordHash","passwordChangedAt",blocked,"tokenVersion","failedLogins","lockedUntil",'
                '"lastLogin","loginsCount","importedFrom","createdAt","updatedAt",'
                '"mfaEnabled","mfaSecret","mfaBackupCodes","mfaLastStep"')
REJECTED = 'Identity update was not accepted. Check the account details and password policy.'
INVALID_LINK = 'This link is invalid or has expired. Ask for a new one.'


def now():
    return datetime.now(timezone.utc)


def secret():
    value = get_settings().auth_jwt_secret
    if len(value) < 32:
        raise HTTPException(503, 'Sign-in is not configured')
    return value


# ---- Passwords ---------------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), PBKDF2_ITERATIONS).hex()
    return f'pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}'


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        hash_password(password)  # the same work for unknown accounts, so timing does not reveal them
        return False
    try:
        algorithm, iterations, salt, expected = encoded.split('$')
        if algorithm != 'pbkdf2_sha256':
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), int(iterations)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def check_password_rules(password) -> str:
    if not isinstance(password, str) or not PASSWORD_MIN <= len(password) <= PASSWORD_MAX or not password.strip():
        raise HTTPException(400, f'Use a password of {PASSWORD_MIN} to {PASSWORD_MAX} characters.')
    return password


# ---- Account views (the shapes the LMS reads) ---------------------------------------------------------------------

def _iso(value):
    if not value:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def user_view(row):
    return {
        'user_id': row['id'], 'email': row['email'], 'email_verified': row['emailVerified'],
        'name': row['name'] or row['email'], 'nickname': row['nickname'] or row['email'].split('@')[0],
        'picture': row['picture'], 'phone_number': row['phoneNumber'],
        'user_metadata': row['userMetadata'] or {}, 'app_metadata': row['appMetadata'] or {},
        'blocked': row['blocked'], 'created_at': _iso(row['createdAt']), 'updated_at': _iso(row['updatedAt']),
        'last_login': _iso(row['lastLogin']), 'logins_count': row['loginsCount'],
        'last_password_reset': _iso(row['passwordChangedAt']),
        'multifactor': ['totp'] if row['mfaEnabled'] else [],  # 2-step login is on
        'identities':[{'connection': 'fiona-lms', 'provider': 'fiona', 'user_id': row['id'], 'isSocial': False}],
    }


def _role_view(row):
    return {'id': row['id'], 'name': row['name'], 'description': row['description']}


def _page(rows, params, key):
    per_page = int(params.get('per_page', 50))
    start = int(params.get('page', 0)) * per_page
    page = rows[start:start + per_page]
    if str(params.get('include_totals', '')).lower() == 'true':
        return {key: page, 'total': len(rows), 'start': start, 'limit': per_page, 'length': len(page)}
    return page


def _only_fields(rows, params):
    fields = [f.strip() for f in str(params.get('fields') or '').split(',') if f.strip()]
    if not fields:
        return rows
    if str(params.get('include_fields', 'true')).lower() == 'false':
        return [{k: v for k, v in row.items() if k not in fields} for row in rows]
    return [{k: row.get(k) for k in fields} for row in rows]


SORT = {'created_at': '"createdAt"', 'user_id': 'id', 'email': 'lower(email)', 'name': 'lower(name)',
        'last_login': '"lastLogin"', 'updated_at': '"updatedAt"'}


def _users_query(params):
    where, args = [], []
    q = str(params.get('q') or '').strip()
    for clause in (c.strip() for c in re.split(r'\s+AND\s+', q) if c.strip()):
        ids = re.fullmatch(r'user_id:\((.*)\)', clause, re.S)
        if ids:
            where.append('id = ANY(%s)')
            args.append([json.loads(x) for x in re.split(r'\s+OR\s+', ids[1].strip()) if x])
        elif clause.strip('()') in ('blocked:true', 'blocked:false'):
            where.append('blocked = %s')
            args.append(clause.strip('()').endswith('true'))
        else:
            raise HTTPException(503, 'Unsupported identity directory query')
    field, _, direction = str(params.get('sort') or 'created_at:1').partition(':')
    order = f'{SORT.get(field, SORT["created_at"])} {"DESC" if direction == "-1" else "ASC"} NULLS LAST, id'
    return ('WHERE ' + ' AND '.join(where) if where else ''), args, order


# ---- Directory reads (GET) ---------------------------------------------------------------------

def _user_row(db, user_id, lock=False):
    row = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" WHERE id=%s' + (' FOR UPDATE' if lock else ''),
                     (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'User not found')
    return row


def _role_row(db, role_id):
    row = db.execute('SELECT id,name,description FROM "AuthRole" WHERE id=%s', (role_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Role not found')
    return row


def permissions_of(db, user_id):
    rows = db.execute('''SELECT DISTINCT p.permission FROM "AuthUserRole" ur
        JOIN "AuthRolePermission" p ON p."roleId"=ur."roleId" WHERE ur."userId"=%s ORDER BY 1''', (user_id,)).fetchall()
    return [r['permission'] for r in rows]


def get(path, params=None):
    params = params or {}
    with lms_connection() as db:
        if path == 'users':
            where, args, order = _users_query(params)
            rows = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" {where} ORDER BY {order}', tuple(args) or None).fetchall()
            return _page(_only_fields([user_view(r) for r in rows], params), params, 'users')
        if path == 'users-by-email':
            rows = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" WHERE lower(email)=%s',
                              (str(params.get('email') or '').strip().lower(),)).fetchall()
            return _only_fields([user_view(r) for r in rows], params)
        match = re.fullmatch(r'users/([^/]+)(/roles|/permissions)?', path)
        if match:
            user_id = unquote(match[1])
            row = _user_row(db, user_id)
            if not match[2]:
                return _only_fields([user_view(row)], params)[0]
            if match[2] == '/roles':
                roles = db.execute('''SELECT r.id,r.name,r.description FROM "AuthUserRole" ur
                    JOIN "AuthRole" r ON r.id=ur."roleId" WHERE ur."userId"=%s ORDER BY r.name''', (user_id,)).fetchall()
                return _page([_role_view(r) for r in roles], params, 'roles')
            sources = {}
            for r in db.execute('''SELECT p.permission,r.id,r.name FROM "AuthUserRole" ur JOIN "AuthRole" r ON r.id=ur."roleId"
                    JOIN "AuthRolePermission" p ON p."roleId"=r.id WHERE ur."userId"=%s ORDER BY p.permission,r.name''',
                    (user_id,)).fetchall():
                sources.setdefault(r['permission'], []).append(
                    {'source_id': r['id'], 'source_name': r['name'], 'source_type': 'ROLE'})
            return _page([{'permission_name': p, 'description': '', **RESOURCE_SERVER, 'sources': s}
                          for p, s in sources.items()], params, 'permissions')
        if path == 'roles':
            name = str(params.get('name_filter') or '').strip().lower()
            rows = db.execute('SELECT id,name,description FROM "AuthRole" WHERE %s::text=\'\' '
                              'OR position(%s::text in lower(name))>0 ORDER BY name', (name, name)).fetchall()
            return _page([_role_view(r) for r in rows], params, 'roles')
        match = re.fullmatch(r'roles/([^/]+)(/users|/permissions)?', path)
        if match:
            role = _role_row(db, unquote(match[1]))
            if not match[2]:
                return _role_view(role)
            if match[2] == '/users':
                rows = db.execute('''SELECT u.id AS user_id,u.email,u.name,u.picture FROM "AuthUserRole" ur
                    JOIN "AuthUser" u ON u.id=ur."userId" WHERE ur."roleId"=%s ORDER BY u.id''', (role['id'],)).fetchall()
                return _page([dict(r) for r in rows], params, 'users')
            rows = db.execute('SELECT permission FROM "AuthRolePermission" WHERE "roleId"=%s ORDER BY permission',
                              (role['id'],)).fetchall()
            return _page([{'permission_name': r['permission'], 'description': '', **RESOURCE_SERVER} for r in rows],
                         params, 'permissions')
    raise HTTPException(503, 'Unsupported identity directory request')


# ---- Directory writes (POST / DELETE / PATCH) --------------------------------------------------

def _clean_email(value):
    email = str(value or '').strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email):
        raise HTTPException(400, REJECTED)
    return email


def _merge(old, changes):
    """Metadata updates: top-level keys merge; a key set to null is removed."""
    merged = {**(old or {}), **(changes or {})}
    return {k: v for k, v in merged.items() if v is not None}


def revoke_sessions(db, user_id, keep=None):
    db.execute('''UPDATE "AuthSession" SET "revokedAt"=now() WHERE "userId"=%s AND "revokedAt" IS NULL
        AND (%s::text IS NULL OR id<>%s)''', (user_id, keep, keep))


def create_user(db, body):
    email = _clean_email(body.get('email'))
    password = body.get('password')
    if password is not None:
        check_password_rules(password)
    if db.execute('SELECT 1 FROM "AuthUser" WHERE lower(email)=%s', (email,)).fetchone():
        raise HTTPException(409, REJECTED)
    user_id = 'local|' + secrets.token_hex(12)
    try:
        with db.transaction():
            row = db.execute(f'''INSERT INTO "AuthUser" (id,email,"emailVerified",name,nickname,picture,"phoneNumber",
                "userMetadata","appMetadata","passwordHash","passwordChangedAt",blocked)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s) RETURNING {USER_COLUMNS}''', (
                user_id, email, bool(body.get('email_verified', False)), str(body.get('name') or email).strip()[:200],
                body.get('nickname'), body.get('picture'), body.get('phone_number'),
                json.dumps(_merge({}, body.get('user_metadata'))), json.dumps(_merge({}, body.get('app_metadata'))),
                hash_password(password) if password else None, now() if password else None,
                bool(body.get('blocked', False)))).fetchone()
    except IntegrityError:
        raise HTTPException(409, REJECTED) from None
    return user_view(row)


def write(method, path, body=None):
    body = body or {}
    with lms_connection() as db:
        if method == 'POST' and path == 'users':
            return create_user(db, body)
        match = re.fullmatch(r'users/([^/]+)(/roles)?', path)
        if match:
            user_id = unquote(match[1])
            _user_row(db, user_id)
            if match[2] and method in ('POST', 'DELETE'):
                role_ids = [str(r) for r in body.get('roles') or []]
                for role_id in role_ids:
                    _role_row(db, role_id)
                if method == 'POST':
                    for role_id in role_ids:
                        db.execute('INSERT INTO "AuthUserRole" ("userId","roleId") VALUES (%s,%s) ON CONFLICT DO NOTHING',
                                   (user_id, role_id))
                else:
                    db.execute('DELETE FROM "AuthUserRole" WHERE "userId"=%s AND "roleId"=ANY(%s)', (user_id, role_ids))
                return None
            if not match[2] and method == 'DELETE':
                db.execute('DELETE FROM "AuthUser" WHERE id=%s', (user_id,))
                return None
        if method == 'POST' and path == 'tickets/password-change':
            row = _user_row(db, str(body.get('user_id') or ''))
            purpose = 'account_setup' if body.get('purpose') != 'password_reset' else 'password_reset'
            return {'ticket': link_url(make_link(row, purpose), purpose)}
        if method == 'POST' and path == 'jobs/verification-email':
            row = _user_row(db, str(body.get('user_id') or ''))
            send_link(row, 'verify_email')
            return {'type': 'verification_email', 'status': 'completed', 'id': 'job_local'}
    raise HTTPException(503, 'Unsupported identity directory request')


def patch(path, body):
    match = re.fullmatch(r'users/([^/]+)', path)
    if not match:
        raise HTTPException(503, 'Unsupported identity directory request')
    user_id = unquote(match[1])
    with lms_connection() as db:
        row = _user_row(db, user_id, lock=True)
        changes, sign_out = {}, False
        if 'name' in body:
            changes['name'] = str(body['name'] or '').strip()[:200] or row['email']
        if 'email' in body:
            email = _clean_email(body['email'])
            if email != row['email'].lower():
                if db.execute('SELECT 1 FROM "AuthUser" WHERE lower(email)=%s AND id<>%s', (email, user_id)).fetchone():
                    raise HTTPException(409, 'Profile update was not accepted. Check the email or contact support.')
                changes['email'] = email
                changes['emailVerified'] = bool(body.get('email_verified', False))
        if 'email_verified' in body and 'emailVerified' not in changes:
            changes['emailVerified'] = bool(body['email_verified'])
        if 'password' in body:
            changes['passwordHash'] = hash_password(check_password_rules(body['password']))
            changes['passwordChangedAt'] = now()
            sign_out = True
        if 'blocked' in body:
            changes['blocked'] = bool(body['blocked'])
            sign_out = sign_out or changes['blocked']
        for key, column in (('picture', 'picture'), ('nickname', 'nickname'), ('phone_number', 'phoneNumber')):
            if key in body:
                changes[column] = body[key]
        for key, column in (('user_metadata', 'userMetadata'), ('app_metadata', 'appMetadata')):
            if key in body:
                changes[column] = json.dumps(_merge(row[column], body[key]))
        if sign_out:
            changes['tokenVersion'] = row['tokenVersion'] + 1
        if not changes:
            return user_view(row)
        assignments = ','.join(f'"{c}"=%s' + ('::jsonb' if c in ('userMetadata', 'appMetadata') else '') for c in changes)
        try:
            with db.transaction():
                updated = db.execute(f'UPDATE "AuthUser" SET {assignments},"updatedAt"=now() WHERE id=%s RETURNING {USER_COLUMNS}',
                                     (*changes.values(), user_id)).fetchone()
        except IntegrityError:
            raise HTTPException(409, 'Profile update was not accepted. Check the email or contact support.') from None
        if sign_out:
            revoke_sessions(db, user_id)
        return user_view(updated)


# ---- Throttling --------------------------------------------------------------------------------

def throttled(key, limit, seconds):
    """Count an attempt; True once `key` has more than `limit` attempts within `seconds`."""
    with lms_connection() as db:
        count = db.execute('''INSERT INTO "AuthThrottle" (key,count,"resetAt") VALUES (%s,1,now()+make_interval(secs=>%s))
            ON CONFLICT (key) DO UPDATE SET
              count=CASE WHEN "AuthThrottle"."resetAt"<now() THEN 1 ELSE "AuthThrottle".count+1 END,
              "resetAt"=CASE WHEN "AuthThrottle"."resetAt"<now() THEN EXCLUDED."resetAt" ELSE "AuthThrottle"."resetAt" END
            RETURNING count''', (key[:300], seconds)).fetchone()['count']
        if secrets.randbelow(200) == 0:
            db.execute('DELETE FROM "AuthThrottle" WHERE "resetAt"<now()')
    return count > limit


# ---- Sessions and access tokens ----------------------------------------------------------------

def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def profile(row):
    return {'sub': row['id'], 'email': row['email'], 'name': row['name'] or row['email'],
            'picture': row['picture'], 'email_verified': row['emailVerified']}


def access_token(db, row, session_id):
    minutes = max(1, min(get_settings().auth_access_minutes, 60))
    issued = now()
    claims = {**profile(row), 'sid': session_id, 'permissions': permissions_of(db, row['id']),
              'iat': issued, 'exp': issued + timedelta(minutes=minutes), 'iss': ISSUER, 'aud': AUDIENCE}
    return jwt.encode(claims, secret(), algorithm='HS256'), minutes * 60


def verify_access_token(token):
    return jwt.decode(token, secret(), algorithms=['HS256'], audience=AUDIENCE, issuer=ISSUER, leeway=5,
                      options={'require': ['exp', 'iat', 'sub', 'sid', 'iss', 'aud']})


def _idle_minutes(db):
    row = db.execute('SELECT "sessionTimeoutMinutes" FROM "AppSettings" ORDER BY id LIMIT 1').fetchone()
    return max(5, int(row['sessionTimeoutMinutes'])) if row and row['sessionTimeoutMinutes'] else 1440


def start_session(db, row, user_agent='', ip=''):
    token, session_id = secrets.token_urlsafe(32), secrets.token_hex(12)
    db.execute('''INSERT INTO "AuthSession" (id,"userId","tokenHash","tokenVersion","expiresAt","userAgent",ip)
        VALUES (%s,%s,%s,%s,now()+make_interval(days=>%s),%s,%s)''',
        (session_id, row['id'], _token_hash(token), row['tokenVersion'], max(1, get_settings().auth_session_days),
         (user_agent or '')[:300], (ip or '')[:64]))
    db.execute('''UPDATE "AuthUser" SET "lastLogin"=now(),"loginsCount"="loginsCount"+1,"failedLogins"=0,
        "lockedUntil"=NULL WHERE id=%s''', (row['id'],))
    token_value, expires_in = access_token(db, row, session_id)
    return {'accessToken': token_value, 'sessionToken': token, 'expiresIn': expires_in, 'user': profile(row)}


def refresh_session(token):
    expired = HTTPException(401, 'Your session has ended. Sign in again.')
    with lms_connection() as db:
        session = db.execute('''SELECT id,"userId","tokenVersion","expiresAt","lastSeenAt","revokedAt"
            FROM "AuthSession" WHERE "tokenHash"=%s FOR UPDATE''', (_token_hash(token),)).fetchone()
        if not session or session['revokedAt'] or session['expiresAt'] <= now():
            raise expired
        idle = session['lastSeenAt'] + timedelta(minutes=_idle_minutes(db)) <= now()
        if idle:
            db.execute('UPDATE "AuthSession" SET "revokedAt"=now() WHERE id=%s', (session['id'],))
    if idle:
        raise expired  # raised after the block, so the revocation is saved
    with lms_connection() as db:
        row = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" WHERE id=%s', (session['userId'],)).fetchone()
        if not row or row['blocked'] or row['tokenVersion'] != session['tokenVersion']:
            raise expired
        from .two_step import is_required
        if not row['mfaEnabled'] and is_required(db, row['id']):
            raise expired  # 2-step login is required for this account: sign in again to set it up
        if not db.execute('''UPDATE "AuthSession" SET "lastSeenAt"=now() WHERE id=%s AND "revokedAt" IS NULL
                RETURNING id''', (session['id'],)).fetchone():
            raise expired
        token_value, expires_in = access_token(db, row, session['id'])
        return {'accessToken': token_value, 'expiresIn': expires_in, 'user': profile(row)}


def end_session(token):
    with lms_connection() as db:
        db.execute('UPDATE "AuthSession" SET "revokedAt"=now() WHERE "tokenHash"=%s AND "revokedAt" IS NULL',
                   (_token_hash(token),))


# ---- Sign-in -----------------------------------------------------------------------------------

def record_failure(db, user_id):
    """A wrong password or 2-step code. Five in a row lock the account for five minutes; the count
    then starts again."""
    db.execute('''UPDATE "AuthUser" SET
        "failedLogins"=CASE WHEN "failedLogins"+1>=%s THEN 0 ELSE "failedLogins"+1 END,
        "lockedUntil"=CASE WHEN "failedLogins"+1>=%s THEN now()+make_interval(mins=>%s) END,
        "updatedAt"=now() WHERE id=%s''', (LOCK_AFTER, LOCK_AFTER, LOCK_MINUTES, user_id))


def sign_in(email, password, ip='', user_agent=''):
    """A session, or {'twoStep': 'code' | 'setup', 'challenge'} when 2-step login comes next."""
    email = str(email or '').strip().lower()
    wrong = HTTPException(401, 'Wrong email or password.')
    if throttled('login-ip:' + (ip or 'unknown'), 30, 600) or throttled('login-email:' + email, 10, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    with lms_connection() as db:
        row = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" WHERE lower(email)=%s', (email,)).fetchone()
    if row and row['lockedUntil'] and row['lockedUntil'] > now():
        verify_password(password, None)
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    valid = verify_password(password, row['passwordHash'] if row else None)
    with lms_connection() as db:
        if row and not valid:
            record_failure(db, row['id'])
        elif row and not row['blocked']:
            from .two_step import after_password
            return after_password(db, row, user_agent, ip)
    if row and valid and row['blocked']:
        raise HTTPException(403, 'This account is blocked. Contact your administrator.')
    raise wrong


def change_password(user_id, session_id, current, new):
    check_password_rules(new)
    with lms_connection() as db:
        row = _user_row(db, user_id)
    if not verify_password(current, row['passwordHash']):
        raise HTTPException(400, 'Your current password is not right.')
    with lms_connection() as db:
        version = row['tokenVersion'] + 1
        db.execute('''UPDATE "AuthUser" SET "passwordHash"=%s,"passwordChangedAt"=now(),"tokenVersion"=%s,
            "updatedAt"=now() WHERE id=%s''', (hash_password(new), version, user_id))
        revoke_sessions(db, user_id, keep=session_id)  # other browsers are signed out; this one stays
        db.execute('UPDATE "AuthSession" SET "tokenVersion"=%s WHERE id=%s', (version, session_id))
    notify_password_changed(row)


# ---- Password and verification links -----------------------------------------------------------

def _fingerprint(row, purpose):
    if purpose == 'verify_email':
        basis = f"{row['id']}:{row['email'].lower()}:{row['emailVerified']}"
    else:
        basis = f"{row['id']}:{row['passwordHash'] or ''}:{row['tokenVersion']}"
    return hashlib.sha256(basis.encode()).hexdigest()[:32]


def make_link(row, purpose):
    issued = now()
    return jwt.encode({'sub': row['id'], 'purpose': purpose, 'fp': _fingerprint(row, purpose), 'iat': issued,
                       'exp': issued + timedelta(minutes=LINK_MINUTES[purpose]), 'iss': ISSUER, 'aud': LINK_AUDIENCE},
                      secret(), algorithm='HS256')


def link_url(token, purpose):
    base = get_settings().app_base_url.rstrip('/')
    if not base:
        raise HTTPException(503, 'APP_BASE_URL is not configured')
    return f"{base}/{'verify-email' if purpose == 'verify_email' else 'set-password'}#token={token}"


def read_link(db, token, lock=False):
    invalid = HTTPException(400, INVALID_LINK)
    try:
        claims = jwt.decode(token, secret(), algorithms=['HS256'], audience=LINK_AUDIENCE, issuer=ISSUER, leeway=5,
                            options={'require': ['exp', 'iat', 'sub', 'purpose', 'fp']})
    except jwt.PyJWTError:
        raise invalid from None
    if claims['purpose'] not in LINK_MINUTES:
        raise invalid
    try:
        row = _user_row(db, claims['sub'], lock=lock)
    except HTTPException:
        raise invalid from None
    if row['blocked'] or not hmac.compare_digest(_fingerprint(row, claims['purpose']), str(claims['fp'])):
        raise invalid
    return row, claims['purpose']


def send_link(row, purpose):
    from .account_emails import send_account_email
    return send_account_email(purpose, row, link_url(make_link(row, purpose), purpose))


def notify_password_changed(row):
    from .account_emails import send_account_email
    try:
        send_account_email('password_changed', row)
    except HTTPException:
        logger.warning('Password changed notice could not be sent')


def request_password_reset(email, ip=''):
    """Always answers the same way, so the form cannot be used to find out which accounts exist."""
    email = str(email or '').strip().lower()
    if throttled('forgot-ip:' + (ip or 'unknown'), 10, 600) or throttled('forgot-email:' + email, 3, 900):
        return
    with lms_connection() as db:
        row = db.execute(f'SELECT {USER_COLUMNS} FROM "AuthUser" WHERE lower(email)=%s', (email,)).fetchone()
    if row and not row['blocked']:
        try:
            send_link(row, 'password_reset' if row['passwordHash'] or row['importedFrom'] else 'account_setup')
        except HTTPException:
            logger.warning('Password reset email could not be sent')


def link_details(token):
    with lms_connection() as db:
        row, purpose = read_link(db, token)
    return {'name': row['name'], 'email': row['email'], 'purpose': purpose}


def set_password_from_link(token, password, ip='', user_agent=''):
    check_password_rules(password)
    with lms_connection() as db:
        row, purpose = read_link(db, token, lock=True)
        if purpose == 'verify_email':
            raise HTTPException(400, INVALID_LINK)
        version = row['tokenVersion'] + 1
        # The link proves the person reads this inbox, so the email counts as verified too.
        updated = db.execute(f'''UPDATE "AuthUser" SET "passwordHash"=%s,"passwordChangedAt"=now(),"tokenVersion"=%s,
            "emailVerified"=true,"failedLogins"=0,"lockedUntil"=NULL,"updatedAt"=now() WHERE id=%s RETURNING {USER_COLUMNS}''',
            (hash_password(password), version, row['id'])).fetchone()
        revoke_sessions(db, row['id'])
        from .two_step import after_password
        session = after_password(db, updated, user_agent, ip)  # the link does not skip 2-step login
    if purpose == 'password_reset':
        notify_password_changed(updated)
    return session


def verify_email_from_link(token):
    with lms_connection() as db:
        row, purpose = read_link(db, token, lock=True)
        if purpose != 'verify_email':
            raise HTTPException(400, INVALID_LINK)
        db.execute('UPDATE "AuthUser" SET "emailVerified"=true,"updatedAt"=now() WHERE id=%s', (row['id'],))
    return {'email': row['email']}
