"""Read-only admin directory and shared account-status rules.

Blocked overrides every role. Trainee completion means every enrollment is
completed (a certificate alone is not completion). Trainer completion is not
modelled; trainers use their active profile. No payment/expiry jobs run here.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic
from typing import Literal
from urllib.parse import quote
from fastapi import HTTPException
from .database import lms_connection
from .identity_admin import management_get, management_list

UserStatus = Literal['Active', 'Inactive', 'Completed', 'Blocked']
_snapshot_lock = Lock()
_snapshot = None
_snapshot_until = 0.0


def clear_identity_cache():
    global _snapshot, _snapshot_until
    with _snapshot_lock:
        _snapshot = None
        _snapshot_until = 0.0


def identity_snapshot():
    """Single-flight short cache for dropdown/search bursts, not authorization.

    Local identity writes invalidate immediately. Changes made in Auth0 itself
    appear within 20 seconds. Enrollment status is always queried fresh.
    """
    global _snapshot, _snapshot_until
    from .user_admin import roles_list
    with _snapshot_lock:
        if _snapshot is not None and monotonic() < _snapshot_until:
            return _snapshot
        with ThreadPoolExecutor(max_workers=4) as pool:
            users_future = pool.submit(identity_users)
            roles = roles_list()
            memberships = list(pool.map(lambda r: management_list('roles/' + quote(r['id'], safe='') + '/users'), roles))
            users = users_future.result()
        _snapshot = (users, roles, memberships)
        _snapshot_until = monotonic() + 20
        return _snapshot


def account_status(blocked, roles, enrollment=None, trainer_active=False):
    if blocked:
        return 'Blocked'
    enrollment = enrollment or {}
    if 'trainee' in roles:
        if enrollment.get('identityBlocked') or (enrollment.get('expired') and not enrollment.get('current')):
            return 'Blocked'
        if enrollment.get('manualHold'):
            return 'Inactive'
        if enrollment.get('active'):
            return 'Active'
        if enrollment.get('total', 0) > 0 and enrollment.get('completed') == enrollment['total']:
            return 'Completed'
        return 'Inactive'
    if 'trainer' in roles:
        return 'Active' if trainer_active else 'Inactive'
    return 'Active'  # Other staff accounts have no enrollment lifecycle.


def status_facts(db, ids):
    enrollments = db.execute('''SELECT "userId", count(*) AS total,
        count(*) FILTER (WHERE status='COMPLETED') AS completed,
        bool_or(status='ACTIVE' AND ("expiresAt" IS NULL OR "expiresAt">now())) AS active,
        bool_or(status IN ('ACTIVE','COMPLETED') AND ("expiresAt" IS NULL OR "expiresAt">now())) AS current,
        bool_or(status='EXPIRED' OR (status IN ('ACTIVE','COMPLETED') AND "expiresAt"<=now())) AS expired
        FROM "Enrollment" WHERE "userId"=ANY(%s) GROUP BY "userId"''', (ids,)).fetchall()
    profiles = db.execute('SELECT "userId",active FROM "TrainerProfile" WHERE "userId"=ANY(%s)', (ids,)).fetchall()
    facts = {e['userId']: e for e in enrollments}
    for state in db.execute('''SELECT "userId","manualHold","identityBlocked" FROM "TraineeAccessState"
        WHERE "userId"=ANY(%s)''', (ids,)).fetchall():
        facts.setdefault(state['userId'], {}).update(state)
    return facts, {p['userId']: p['active'] for p in profiles}


def identity_users():
    # Auth0 search is capped at 1,000. Fail explicitly rather than displaying
    # incorrect filter counts for an incomplete directory.
    result = []
    for page in range(10):
        response = management_get('users', {'page': page, 'per_page': 100, 'include_totals': 'true',
            'sort': 'user_id:1', 'fields': 'user_id,name,email,picture,last_login,blocked,email_verified,created_at,phone_number,user_metadata'})
        batch = response if isinstance(response, list) else response.get('users', [])
        if isinstance(response, dict) and response.get('total', 0) > 1000:
            raise HTTPException(503, 'Directory exceeds the identity search limit. Contact support to enable a larger directory index.')
        result.extend(batch)
        if len(batch) < 100 or (isinstance(response, dict) and len(result) >= response.get('total', 1001)):
            return result
    raise HTTPException(503, 'Identity directory search limit reached; results cannot be shown completely.')


def directory():
    users, roles, memberships = identity_snapshot()
    mapping = {}
    for role, members in zip(roles, memberships):
        for member in members:
            mapping.setdefault(member['user_id'], []).append({'roleId': role['id'], 'roleName': role['name']})
    ids = [u['user_id'] for u in users]
    with lms_connection() as db:
        enrollment, profiles = status_facts(db, ids)
        local = {u['id']: u['traineeId'] for u in db.execute('SELECT id,"traineeId" FROM "User" WHERE id=ANY(%s)', (ids,)).fetchall()}
    result = []
    for user in users:
        uid = user['user_id']
        user_roles = mapping.get(uid, [])
        names = [r['roleName'] for r in user_roles]
        result.append(dict(id=uid, name=user.get('name') or user.get('email') or 'Unnamed user',
            email=user.get('email') or '', picture=user.get('picture'), lastLogin=user.get('last_login'),
            blocked=bool(user.get('blocked')), emailVerified=user.get('email_verified'), createdAt=user.get('created_at'),
            role=user_roles[0] if user_roles else None, roles=user_roles, traineeId=local.get(uid),
            status=account_status(user.get('blocked'), names, enrollment.get(uid), profiles.get(uid, False))))
    result.sort(key=lambda u: (u['name'].casefold(), u['id']))
    return result, roles


def filter_users(rows, search='', role='', status=''):
    term = search.strip().casefold()
    return [u for u in rows if (not role or any(r['roleName'] == role for r in u['roles']))
        and (not status or u['status'] == status)
        and (not term or any(term in str(u.get(k) or '').casefold() for k in ('name', 'email', 'traineeId', 'id')))]
