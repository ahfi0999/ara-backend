"""One-time move: copy this environment's Auth0 accounts and roles into our own sign-in tables.

    python scripts/import_auth0_identities.py                                # preview: counts only
    python scripts/import_auth0_identities.py --apply --database fionalms_dev

The LMS itself no longer talks to Auth0; this script is the only thing that still does, and only
when run by hand before an environment switches to our own sign-in. It reads the Auth0 Management
API settings from the environment or the backend .env file (never printed):
AUTH0_ISSUER, AUTH0_AUDIENCE, AUTH0_MANAGEMENT_CLIENT_ID, AUTH0_MANAGEMENT_CLIENT_SECRET and
AUTH0_DB_CONNECTION_NAME (default Username-Password-Authentication). Delete it once every
environment has moved.

Account ids stay the same (auth0|...), so enrollments and progress stay attached.
Auth0 never exports passwords, so imported accounts set a new one with "Forgot password".

Re-running updates names, emails, pictures, blocked state and LMS roles from Auth0. It never
touches a password already stored here. Nothing is written to Auth0.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.orm import engine  # noqa: E402

RENAMED = {'learner': 'trainee'}
ENV_FILE = Path(__file__).resolve().parents[1] / '.env'


def auth0_setting(name, default=''):
    if os.environ.get(name):
        return os.environ[name]
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding='utf-8').splitlines():
            key, sep, value = line.partition('=')
            if sep and key.strip() == name:
                return value.strip().strip('"').strip("'")
    if default:
        return default
    raise SystemExit(f'{name} is not set')


class Auth0:
    def __init__(self):
        self.base = auth0_setting('AUTH0_ISSUER').rstrip('/')
        token = httpx.post(self.base + '/oauth/token', json={
            'grant_type': 'client_credentials', 'audience': self.base + '/api/v2/',
            'client_id': auth0_setting('AUTH0_MANAGEMENT_CLIENT_ID'),
            'client_secret': auth0_setting('AUTH0_MANAGEMENT_CLIENT_SECRET')}, timeout=15)
        token.raise_for_status()
        self.http = httpx.Client(timeout=20, headers={'Authorization': 'Bearer ' + token.json()['access_token']})

    def all(self, path, params=None):
        rows = []
        for page in range(1000):
            for attempt in range(3):
                response = self.http.get(self.base + '/api/v2/' + path, params={**(params or {}), 'page': page, 'per_page': 100})
                if response.status_code != 429 or attempt == 2:
                    break
                time.sleep(2)
            response.raise_for_status()
            batch = response.json()
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise SystemExit('Auth0 directory pagination limit exceeded')


def auth0_directory():
    auth0 = Auth0()
    connection = auth0_setting('AUTH0_DB_CONNECTION_NAME', 'Username-Password-Authentication')
    users = auth0.all('users', {'q': 'identities.connection:' + json.dumps(connection), 'search_engine': 'v3'})
    roles = auth0.all('roles')
    audience = auth0_setting('AUTH0_AUDIENCE')
    members, permissions = {}, {}
    for role in roles:
        members[role['id']] = {u['user_id'] for u in auth0.all(f"roles/{role['id']}/users")}
        permissions[role['id']] = sorted({p['permission_name'] for p in auth0.all(f"roles/{role['id']}/permissions")
                                          if p.get('resource_server_identifier') == audience})
    return users, roles, members, permissions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--database')
    args = parser.parse_args()

    users, roles, members, permissions = auth0_directory()
    ids = {u['user_id'] for u in users}
    print(f'Auth0 connection: {len(users)} accounts ({sum(1 for u in users if u.get("blocked"))} blocked)')
    for role in roles:
        count = len(members[role['id']] & ids)
        if count or permissions[role['id']]:
            print(f"  role {RENAMED.get(role['name'], role['name'])!r}: {count} accounts, "
                  f"{len(permissions[role['id']])} permissions")
    if not args.apply:
        print('Preview only. Add --apply --database <name> to copy.')
        return
    if not args.database:
        parser.error('--database must name the approved target')

    skipped = []
    with engine().begin() as db:
        if db.exec_driver_sql('SELECT current_database()').scalar() != args.database:
            raise SystemExit('Configured database does not match target')
        db.exec_driver_sql("SET LOCAL lock_timeout='5s'")
        local_roles = {}
        for role in roles:
            name = RENAMED.get(role['name'], role['name'])
            if not (members[role['id']] & ids) and not permissions[role['id']]:
                continue
            db.exec_driver_sql('''INSERT INTO "AuthRole" (id,name,description) VALUES (%s,%s,%s)
                ON CONFLICT (name) DO NOTHING''', ('role_' + name.lower().replace(' ', '_'), name, role.get('description') or name))
            role_id = db.exec_driver_sql('SELECT id FROM "AuthRole" WHERE name=%s', (name,)).scalar()
            local_roles[role['id']] = role_id
            if permissions[role['id']]:
                db.exec_driver_sql('DELETE FROM "AuthRolePermission" WHERE "roleId"=%s', (role_id,))
                for permission in permissions[role['id']]:
                    db.exec_driver_sql('''INSERT INTO "AuthRolePermission" ("roleId",permission) VALUES (%s,%s)
                        ON CONFLICT DO NOTHING''', (role_id, permission))
        for user in users:
            email = (user.get('email') or '').strip().lower()
            clash = db.exec_driver_sql('SELECT id FROM "AuthUser" WHERE lower(email)=%s AND id<>%s',
                                       (email, user['user_id'])).scalar()
            if not email or clash:
                skipped.append(user['user_id'])
                continue
            db.exec_driver_sql('''INSERT INTO "AuthUser" (id,email,"emailVerified",name,nickname,picture,"phoneNumber",
                "userMetadata","appMetadata",blocked,"lastLogin","loginsCount","importedFrom","createdAt","updatedAt")
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s::timestamptz,%s,'auth0',
                        COALESCE(%s::timestamptz,now()),now())
                ON CONFLICT (id) DO UPDATE SET email=EXCLUDED.email,"emailVerified"=EXCLUDED."emailVerified",
                    name=EXCLUDED.name,nickname=EXCLUDED.nickname,picture=EXCLUDED.picture,
                    "phoneNumber"=EXCLUDED."phoneNumber","userMetadata"=EXCLUDED."userMetadata",
                    "appMetadata"=EXCLUDED."appMetadata",blocked=EXCLUDED.blocked,
                    "lastLogin"=GREATEST("AuthUser"."lastLogin",EXCLUDED."lastLogin"),
                    "loginsCount"=GREATEST("AuthUser"."loginsCount",EXCLUDED."loginsCount"),"updatedAt"=now()''', (
                user['user_id'], email, bool(user.get('email_verified')), user.get('name') or email,
                user.get('nickname'), user.get('picture'), user.get('phone_number'),
                json.dumps(user.get('user_metadata') or {}), json.dumps(user.get('app_metadata') or {}),
                bool(user.get('blocked')), user.get('last_login'), int(user.get('logins_count') or 0),
                user.get('created_at')))
            db.exec_driver_sql('DELETE FROM "AuthUserRole" WHERE "userId"=%s AND "roleId"=ANY(%s)',
                               (user['user_id'], list(local_roles.values())))
            for auth0_role, role_id in local_roles.items():
                if user['user_id'] in members[auth0_role]:
                    db.exec_driver_sql('''INSERT INTO "AuthUserRole" ("userId","roleId") VALUES (%s,%s)
                        ON CONFLICT DO NOTHING''', (user['user_id'], role_id))
    print(f'Copied {len(users) - len(skipped)} accounts and {len(local_roles)} roles.')
    if skipped:
        print(f'Skipped {len(skipped)} accounts with no email or an email already used by another account:')
        for user_id in skipped:
            print('  ', user_id)


if __name__ == '__main__':
    main()
