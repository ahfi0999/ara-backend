import logging
import re
from typing import Annotated
from .user_directory import UserStatus, directory, filter_users
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from .auth import ALIASES, Principal, authenticate, require_permission
from .identity_admin import management_get, management_patch, management_write, management_list
from .models import User
from .orm import unit_of_work
from .trainee_access import TraineeProfile
from .admin_activity import record_activity

log = logging.getLogger(__name__)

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
    from .identity_local import _user_row, send_link
    from .database import lms_connection
    with lms_connection() as db:
        row = _user_row(db, principal.subject)
    send_link(row, 'password_reset')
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
def users(page: Annotated[int, Query(ge=0, le=9999)] = 0,
          search: Annotated[str, Query(max_length=200)] = '', role: str = '',
          status: UserStatus | None = None):
    rows, role_rows = directory()
    filtered = filter_users(rows, search, role.lower(), status)
    return {'result': 'success', 'users': filtered[page*25:(page+1)*25],
        'total': len(filtered), 'roles': role_rows}


class BlockBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)
    blocked: bool = Field(strict=True)


@router.post('/block', dependencies=[Depends(require_permission('admin:dashboards'))])
def block(body: BlockBody, principal: Annotated[Principal, Depends(authenticate)]):
    from .database import lms_connection
    # Persist the block in the same transaction as the identity operation so
    # existing LMS sessions cannot continue reading course content after blocking.
    with lms_connection() as db:
        db.execute('''INSERT INTO "TraineeAccessState" ("userId","identityBlocked") VALUES (%s,%s)
            ON CONFLICT ("userId") DO UPDATE SET "identityBlocked"=EXCLUDED."identityBlocked","updatedAt"=now()''',
            (body.userId, body.blocked))
        management_patch('users/' + quote(body.userId, safe=''), {'blocked': body.blocked})
        record_activity(db, principal, body.userId, 'Account blocked' if body.blocked else 'Account unblocked', {})
    return {'result': 'success', 'blocked': body.blocked}


class UserBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)


@router.post('/two-step-reset', dependencies=[Depends(require_permission('admin:dashboards'))])
def two_step_reset(body: UserBody, principal: Annotated[Principal, Depends(authenticate)]):
    """Lost phone: turn off the person's 2-step login and sign them out."""
    from .database import lms_connection
    from .identity_admin import directory_changed
    from .two_step import reset_by_admin
    reset_by_admin(principal.subject, body.userId)
    directory_changed()
    with lms_connection() as db:
        record_activity(db, principal, body.userId, '2-step login reset', {})
    return {'result': 'success'}


class RoleBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)
    roleId: str = Field(min_length=1, max_length=255)


class UpdateBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str | None = Field(default=None, min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    password: str | None = Field(default=None, min_length=8, max_length=128, repr=False)
    roleId: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator('name')
    @classmethod
    def user_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('Name is required')
        return value

    @field_validator('email')
    @classmethod
    def user_email(cls, value):
        value = value.strip().lower()
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Invalid email')
        return value


def selected_role(role_id):
    role = management_get('roles/' + quote(role_id, safe=''), {})
    name = role_name(role.get('name'))
    if name not in LMS_ROLES:
        raise HTTPException(400, 'Choose one of the four LMS roles')
    return name


def apply_primary_role(user_id, role_id, selected_name=None):
    name = selected_name or selected_role(role_id)
    path = 'users/' + quote(user_id, safe='')
    current = management_list(path + '/roles')
    old_ids = [r['id'] for r in current if role_name(r.get('name')) in LMS_ROLES and r['id'] != role_id]
    if old_ids:
        management_write('DELETE', path + '/roles', {'roles': old_ids})
    try:
        management_write('POST', path + '/roles', {'roles': [role_id]})
    except Exception:
        if old_ids:
            management_write('POST', path + '/roles', {'roles': old_ids})
        raise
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
def assign_role(body: RoleBody, principal: Annotated[Principal, Depends(authenticate)]):
    name = selected_role(body.roleId)
    path = 'users/' + quote(body.userId, safe='')
    profile = management_get(path, {})
    apply_primary_role(body.userId, body.roleId, name)
    with unit_of_work() as db:
        sync_role(db, body.userId, profile, name)
        record_activity(db, principal, body.userId, 'Account role updated', {'role': name}, orm=True)
    return {'result': 'success', 'message': 'Primary role updated. The user must sign out and sign in for refreshed permissions.'}


@router.patch('/{user_id}', dependencies=[Depends(require_permission('admin:dashboards'))])
def update_user(body: UpdateBody, user_id: Annotated[str, Path(min_length=1, max_length=255)],
                principal: Annotated[Principal, Depends(authenticate)]):
    if body.name is None and body.email is None and body.password is None and body.roleId is None:
        raise HTTPException(400, 'Provide at least one user field to update')

    path = 'users/' + quote(user_id, safe='')
    profile = management_get(path, {})
    payload = {}
    if body.name is not None:
        payload['name'] = body.name
    if body.email is not None:
        payload['email'] = body.email
    if body.password is not None:
        payload['password'] = body.password
    updated = management_patch(path, payload) if payload else profile
    final_profile = {**profile, **(updated or {}), 'name': body.name or profile.get('name'),
        'email': body.email or profile.get('email')}
    role_name_value = None
    if body.roleId is not None:
        role_name_value = apply_primary_role(user_id, body.roleId)
    with unit_of_work() as db:
        record_activity(db, principal, user_id, 'Account updated',
            {'fields': sorted(body.model_fields_set)}, orm=True)
        local = db.get(User, user_id)
        if role_name_value:
            sync_role(db, user_id, final_profile, role_name_value)
        elif local:
            local.name = final_profile.get('name') or local.name
            local.email = final_profile.get('email') or local.email
    return {'result': 'success', 'user': {'id': user_id, 'name': final_profile.get('name'),
        'email': final_profile.get('email')}, 'role': role_name_value}


def remove_lms_profile(user_id):
    with unit_of_work() as db:
        db.execute(text('DELETE FROM "TraineeAccessState" WHERE "userId"=:id'), {'id': user_id})
        db.execute(text('UPDATE "TrainingProgram" SET users=array_remove(users,:id) WHERE :id = ANY(users)'), {'id': user_id})
        # Remove dependent LMS records before removing the identity mirror.
        for table in ('"TrainingCertificate"', '"TopicProgress"', '"Enrollment"', '"TrainerProfile"', '"AppEvent"'):
            db.execute(text(f'DELETE FROM {table} WHERE "userId"=:id'), {'id': user_id})
        db.execute(text('DELETE FROM "TrainerProgramAssignment" WHERE "trainerId"=:id'), {'id': user_id})
        db.execute(text('DELETE FROM "TrainerBatchAssignment" WHERE "trainerId"=:id'), {'id': user_id})
        db.execute(text('DELETE FROM "User" WHERE id=:id'), {'id': user_id})


@router.delete('/{user_id}', dependencies=[Depends(require_permission('admin:dashboards'))])
def delete_user(user_id: Annotated[str, Path(min_length=1, max_length=255)],
                principal: Annotated[Principal, Depends(authenticate)]):
    if principal.subject == user_id:
        raise HTTPException(400, 'You cannot delete your own administrator account')
    try:
        management_write('DELETE', 'users/' + quote(user_id, safe=''))
    except HTTPException as error:
        # The account may already be gone after an earlier failed LMS cleanup.
        # Make the retry idempotent so the LMS mirror can still be removed.
        if error.status_code != 404:
            raise
    remove_lms_profile(user_id)
    return {'result': 'success', 'message': 'User and sign-in account deleted'}


class CreateBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128, repr=False)
    name: str = Field(min_length=1, max_length=200)
    roleId: str = Field(min_length=1, max_length=255)
    profile: TraineeProfile | None = None
    phone: str = Field(default='', max_length=40)
    address: str = Field(default='', max_length=1000)

    @field_validator('email')
    @classmethod
    def email_address(cls, value):
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Invalid email')
        return value.lower()


def send_welcome(user_id: str, name: str, email: str) -> str | None:
    """Email a new account the same welcome as a CSV import: a link to set their own password.
    Returns why it could not be sent, or None when sent. The account is kept either way."""
    from .mail_transport import send_system_html
    from .user_import import invitation
    try:
        ticket = management_write('POST', 'tickets/password-change', {'user_id': user_id})
        send_system_html(email, 'Welcome to ARA Solutions', invitation(name, ticket['ticket'], email))
        return None
    except HTTPException as error:
        log.warning('Welcome email for a new account was not sent: %s', error.detail)
        return str(error.detail)


@router.post('/create', dependencies=[Depends(require_permission('create:users'))])
def create_user(body: CreateBody, principal: Annotated[Principal, Depends(authenticate)]):
    name = selected_role(body.roleId)
    if name == 'trainee' and body.profile is None:
        raise HTTPException(422, 'Complete the required trainee profile fields')
    display_name = f'{body.profile.firstName} {body.profile.lastName}' if name == 'trainee' else body.name
    user = management_write('POST', 'users', {'email': body.email, 'password': body.password,
        'name': display_name, 'email_verified': True,
        **({'user_metadata': {'phoneNumber': body.phone.strip(), 'address': body.address.strip()}} if name == 'trainer' else {})})
    user_id = user['user_id']
    management_write('POST', 'users/' + quote(user_id, safe='') + '/roles', {'roles': [body.roleId]})
    with unit_of_work() as db:
        sync_role(db, user_id, {'name': display_name, 'email': body.email}, name)
        if name == 'trainee':
            db.execute(text('''INSERT INTO "TraineeAccessState" ("userId",profile) VALUES (:id,CAST(:profile AS jsonb))
                ON CONFLICT ("userId") DO UPDATE SET profile=EXCLUDED.profile,"updatedAt"=now()'''),
                {'id': user_id, 'profile': body.profile.model_dump_json()})
        trainee_id = db.get(User, user_id).traineeId
        record_activity(db, principal, user_id, 'Account created', {'role': name}, orm=True)
    problem = send_welcome(user_id, display_name, body.email)
    return {'result': 'success', 'userId': user_id, 'traineeId': trainee_id if name == 'trainee' else None,
            'welcomeEmailSent': problem is None, 'welcomeEmailProblem': problem}
