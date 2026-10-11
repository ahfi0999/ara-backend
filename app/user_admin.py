import re
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from .auth import ALIASES, Principal, authenticate, require_permission
from .identity_admin import management_get, management_patch, management_write, management_list
from .models import User
from .orm import unit_of_work
from .config import get_settings

router = APIRouter(prefix='/api/lms/users', tags=['Users and roles'])
LMS_ROLES = {'admin', 'trainee', 'trainer', 'reporter'}


def role_name(name):
    return 'trainee' if name == 'learner' else name


def roles_list():
    return [{**r, 'name': role_name(r.get('name'))} for r in management_list('roles') if role_name(r.get('name')) in LMS_ROLES]


@router.get('/role-options', dependencies=[Depends(require_permission('create:users'))])
def role_options():
    return [{'id': r['id'], 'name': r['name']} for r in roles_list()]


@router.get('/manage', dependencies=[Depends(require_permission('read:users')),
    Depends(require_permission('update:training-programs')), Depends(require_permission('update:users'))])
def manage_user(email: Annotated[str, Query(max_length=254)]):
    from .models import TrainingProgram
    from sqlalchemy import select
    users = management_get('users-by-email', {'email': email})
    if not users:
        return {'result': 'error', 'message': 'User not found'}
    user = users[0]
    with unit_of_work() as db:
        programs = db.scalars(select(TrainingProgram).where(TrainingProgram.users.any(user['user_id']))).all()
        return {'result': 'success', 'data': dict(id=user['user_id'], email=user.get('email'), name=user.get('name'),
            picture=user.get('picture'), lastLogin=user.get('last_login'), emailVerified=user.get('email_verified', False),
            trainingPrograms=[dict(id=p.id, title=p.title, archived=p.archived) for p in programs])}


def permissions(rows):
    return sorted({ALIASES.get(p['permission_name'], p['permission_name']) for p in rows if isinstance(p.get('permission_name'), str)})


@router.get('/roles', dependencies=[Depends(require_permission('admin:dashboards'))])
def roles():
    result = []
    for role in roles_list():
        path = 'roles/' + quote(role['id'], safe='')
        result.append({**role, 'permissions': permissions(management_list(path + '/permissions')),
            'userCount': len(management_list(path + '/users'))})
    return {'result': 'success', 'roles': result}


@router.get('/rabc')
def own_roles(principal: Annotated[Principal, Depends(authenticate)]):
    path = 'users/' + quote(principal.subject, safe='')
    return {'roles': [role_name(r.get('name')) for r in management_list(path + '/roles')],
        'permissions': permissions(management_list(path + '/permissions'))}


@router.put('/send-email-verfication-link')
def verification_link(principal: Annotated[Principal, Depends(authenticate)]):
    user = management_get('users/' + quote(principal.subject, safe=''), {})
    if user.get('email_verified'):
        raise HTTPException(400, 'Email already verified')
    management_write('POST', 'jobs/verification-email', {'user_id': principal.subject})
    return {'message': 'Email verification link sent'}


@router.post('/password-reset')
def password_reset(principal: Annotated[Principal, Depends(authenticate)]):
    import httpx
    settings = get_settings()
    if not settings.auth0_client_id:
        raise HTTPException(503, 'Password reset is not configured')
    user = management_get('users/' + quote(principal.subject, safe=''), {})
    if not user.get('email'):
        raise HTTPException(400, 'This account does not have an email address')
    try:
        response = httpx.post(settings.auth0_issuer.rstrip('/') + '/dbconnections/change_password', json={
            'client_id': settings.auth0_client_id, 'email': user['email'], 'connection': settings.auth0_db_connection_name}, timeout=20)
        response.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, 'Password reset could not be requested') from None
    return {'message': 'Password reset email requested'}


@router.get('/accessible-content')
def accessible_content(principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    from .database import lms_connection
    from .program_content import can_read_program
    with lms_connection() as db:
        programs = db.execute('''SELECT id,"contentLink" FROM "TrainingProgram" p WHERE NOT archived AND (
            %s=ANY(users) OR EXISTS (SELECT 1 FROM "Enrollment" e WHERE e."trainingProgramId"=p.id AND e."userId"=%s))''',
            (principal.subject, principal.subject)).fetchall()
        return [p['contentLink'] for p in programs if p['contentLink'] and can_read_program(db, principal, p['id'])]


@router.get('/list-with-roles', dependencies=[Depends(require_permission('admin:dashboards'))])
def users(page: Annotated[int, Query(ge=0, le=39)] = 0,
          search: Annotated[str, Query(max_length=200)] = '', role: str = ''):
    role_rows = roles_list()
    mapping = {}
    for r in role_rows:
        for u in management_list('roles/' + quote(r['id'], safe='') + '/users'):
            mapping[u['user_id']] = {'roleId': r['id'], 'roleName': r['name']}
    params = {'per_page': 25, 'page': page, 'include_totals': 'true',
        'fields': 'user_id,name,email,picture,last_login,blocked,email_verified,created_at'}
    if search:
        # Escape Lucene operators while keeping the existing contains search.
        escaped = re.sub(r'([+\-!(){}\[\]^"~*?:\\/\s])', r'\\\1', search)
        params.update(q=f'name:*{escaped}* OR email:*{escaped}*', search_engine='v3')
    response = management_get('users', params)
    source = response if isinstance(response, list) else response.get('users', [])
    rows = [dict(id=u['user_id'], name=u.get('name'), email=u.get('email'), picture=u.get('picture'),
        lastLogin=u.get('last_login'), blocked=u.get('blocked', False), emailVerified=u.get('email_verified'),
        createdAt=u.get('created_at'), role=mapping.get(u['user_id'])) for u in source]
    if role:
        rows = [u for u in rows if (u['role'] or {}).get('roleName') == role.lower()]
    return {'result': 'success', 'users': rows, 'total': response.get('total', len(rows)) if isinstance(response, dict) else len(rows), 'roles': role_rows}


class BlockBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)
    blocked: bool = Field(strict=True)


@router.post('/block', dependencies=[Depends(require_permission('admin:dashboards'))])
def block(body: BlockBody):
    management_patch('users/' + quote(body.userId, safe=''), {'blocked': body.blocked})
    return {'result': 'success', 'blocked': body.blocked}


class RoleBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)
    roleId: str = Field(min_length=1, max_length=255)


def selected_role(role_id):
    role = management_get('roles/' + quote(role_id, safe=''), {})
    name = role_name(role.get('name'))
    if name not in LMS_ROLES:
        raise HTTPException(400, 'Choose one of the four LMS roles')
    return name


def sync_role(db, user_id, user, name):
    values = dict(id=user_id, name=user.get('name') or user.get('email') or name.title(), email=user.get('email') or '')
    db.execute(insert(User).values(**values).on_conflict_do_update(index_elements=[User.id], set_={'name': values['name'], 'email': values['email']}))
    if name == 'trainee':
        db.execute(text('''UPDATE "User" SET "traineeId"='FSI'||nextval('trainee_id_sequence')::text
            WHERE id=:id AND "traineeId" IS NULL'''), {'id': user_id})
    if name == 'trainer':
        db.execute(text('''INSERT INTO "TrainerProfile" ("userId","updatedAt") VALUES (:id,now())
            ON CONFLICT ("userId") DO UPDATE SET active=true,"updatedAt"=now()'''), {'id': user_id})
    else:
        db.execute(text('UPDATE "TrainerProfile" SET active=false,"updatedAt"=now() WHERE "userId"=:id'), {'id': user_id})


@router.post('/assign-role', dependencies=[Depends(require_permission('admin:dashboards'))])
def assign_role(body: RoleBody):
    name = selected_role(body.roleId)
    path = 'users/' + quote(body.userId, safe='')
    profile = management_get(path, {})
    current = management_list(path + '/roles')
    old_ids = [r['id'] for r in current if role_name(r.get('name')) in LMS_ROLES and r['id'] != body.roleId]
    if old_ids:
        management_write('DELETE', path + '/roles', {'roles': old_ids})
    try:
        management_write('POST', path + '/roles', {'roles': [body.roleId]})
    except Exception:
        if old_ids:
            management_write('POST', path + '/roles', {'roles': old_ids})
        raise
    with unit_of_work() as db:
        sync_role(db, body.userId, profile, name)
    return {'result': 'success', 'message': 'Primary role updated. The user must sign out and sign in for refreshed permissions.'}


class CreateBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128, repr=False)
    name: str = Field(min_length=1, max_length=200)
    roleId: str = Field(min_length=1, max_length=255)

    @field_validator('email')
    @classmethod
    def email_address(cls, value):
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Invalid email')
        return value.lower()


@router.post('/create', dependencies=[Depends(require_permission('create:users'))])
def create_user(body: CreateBody):
    name = selected_role(body.roleId)
    user = management_write('POST', 'users', {'email': body.email, 'password': body.password,
        'name': body.name, 'email_verified': True, 'connection': get_settings().auth0_db_connection_name})
    user_id = user['user_id']
    management_write('POST', 'users/' + quote(user_id, safe='') + '/roles', {'roles': [body.roleId]})
    with unit_of_work() as db:
        sync_role(db, user_id, {'name': body.name, 'email': body.email}, name)
        trainee_id = db.get(User, user_id).traineeId
    return {'result': 'success', 'traineeId': trainee_id if name == 'trainee' else None}
