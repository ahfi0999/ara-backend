"""Accounts, roles and permissions for the rest of the LMS.

Modules read and change accounts with directory paths ('users', 'users/{id}', 'users/{id}/roles',
'roles/{id}/users', 'users-by-email', ...). identity_local answers them from our own tables in the
LMS database. Every change clears the cached admin directory so lists show it at once.
"""
from fastapi import HTTPException

from . import identity_local


def directory_changed():
    from .user_directory import clear_identity_cache
    clear_identity_cache()


def management_get(path: str, params: dict):
    return identity_local.get(path, params)


def management_patch(path: str, body: dict):
    result = identity_local.patch(path, body)
    directory_changed()
    return result


def management_write(method: str, path: str, body: dict | None = None):
    result = identity_local.write(method, path, body)
    directory_changed()
    return result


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
