from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin, PERMISSIONS, provision_party

router = APIRouter(prefix='/api/lead-management', tags=['Lead Management people'])


@router.get('/me')
def me(user: LeadAdmin):
    label = user.name if user.name is not None else user.email
    return {'me': dict(id=user.user_id, name=label, email=user.email, role=user.role,
        initials=''.join(word[0] for word in label.strip().split()[:2]).upper(), permissions=PERMISSIONS)}


@router.get('/users')
def users(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows = session.execute(text("SELECT id,email,name,role,active,created_at,false AS has_password,'[]'::json AS groups FROM app_user WHERE tenant_id=:tenant ORDER BY created_at"), {'tenant': user.tenant_id}).mappings().all()
        return {'users': [dict(row) for row in rows]}


ADVISOR_COLUMNS = '''u.id,u.party_id AS "partyId",u.email,u.name,u.phone,u.role,u.active,u.auth0_sub AS "signInId",u.created_at AS "createdAt",
    (SELECT COUNT(*)::int FROM lead l WHERE l.tenant_id=u.tenant_id AND l.advisor_id=u.party_id) AS "leadCount"'''


@router.get('/advisors')
def advisors(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows = session.execute(text(f"SELECT {ADVISOR_COLUMNS} FROM app_user u WHERE u.tenant_id=:tenant AND u.role IN ('admin','advisor') ORDER BY u.active DESC,u.name NULLS LAST,u.email"), {'tenant': user.tenant_id}).mappings().all()
        return {'advisors': [dict(row) for row in rows]}


class AdvisorCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=500)
    email: str = Field(max_length=320, pattern=r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
    phone: str | None = Field(default=None, max_length=100)
    role: Literal['admin', 'advisor'] = 'advisor'


@router.post('/advisors', status_code=201)
def create_advisor(body: AdvisorCreate, user: LeadAdmin):
    params = {**body.model_dump(), 'tenant': user.tenant_id}
    try:
        with tenant_session(user.tenant_id) as session:
            session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 7101))'), {'key': user.tenant_id + ':' + body.email.lower()})
            duplicate = session.execute(text('SELECT id FROM app_user WHERE tenant_id=:tenant AND LOWER(email)=LOWER(:email)'), params).first()
            if duplicate:
                raise HTTPException(409, 'An advisor with that email already exists')
            party = provision_party(session, user.tenant_id, body.email, body.name)
            row = session.execute(text('''INSERT INTO app_user (tenant_id,party_id,email,name,phone,role,active) VALUES (:tenant,:party,:email,:name,:phone,:role,true)
                RETURNING id,party_id AS "partyId",email,name,phone,role,active,auth0_sub AS "signInId",created_at AS "createdAt",0 AS "leadCount"'''),
                {**params, 'party': party}).mappings().one()
            return {'advisor': dict(row)}
    except IntegrityError:
        raise HTTPException(409, 'An advisor with that email already exists') from None


class AdvisorPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=500)
    phone: str | None = Field(default=None, max_length=100)
    role: Literal['admin', 'advisor'] | None = None
    active: bool | None = Field(default=None, strict=True)

    @field_validator('name', 'role', 'active')
    @classmethod
    def nonnull(cls, value):
        if value is None:
            raise ValueError('This field cannot be null')
        return value


@router.patch('/advisors/{advisor_id}')
def update_advisor(advisor_id: UUID, body: AdvisorPatch, user: LeadAdmin):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(400, 'No fields to update')
    # Column names can only come from the validated fixed model.
    sets = ','.join(f'"{field}"=:{field}' for field in fields)
    params = {**fields, 'id': advisor_id, 'tenant': user.tenant_id}
    with tenant_session(user.tenant_id) as session:
        row = session.execute(text(f"UPDATE app_user u SET {sets} WHERE u.id=:id AND u.tenant_id=:tenant AND u.role IN ('admin','advisor') RETURNING {ADVISOR_COLUMNS}"), params).mappings().first()
        if not row:
            raise HTTPException(404, 'Advisor not found')
        if 'name' in fields:
            session.execute(text('UPDATE party SET name=:name WHERE tenant_id=:tenant AND id=:party'), {**params, 'party': row['partyId']})
        return {'advisor': dict(row)}


@router.get('/me/view-preferences')
def preferences(user: LeadAdmin, scope: str = Query(min_length=1, max_length=100)):
    with tenant_session(user.tenant_id) as session:
        rows = session.execute(text('''SELECT view_id AS "viewId",hidden,sort_order AS "sortOrder",updated_at AS "updatedAt"
            FROM user_view_preference WHERE tenant_id=:tenant AND user_id=:user AND scope=:scope'''),
            dict(tenant=user.tenant_id, user=user.user_id, scope=scope)).mappings().all()
        return {'scope': scope, 'preferences': [dict(row) for row in rows]}


class Preference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    viewId: UUID | None = None
    hidden: bool | None = Field(default=None, strict=True)
    sortOrder: int | None = Field(default=None, ge=-2147483648, le=2147483647)


class Preferences(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    scope: str = Field(min_length=1, max_length=100)
    preferences: list[Preference] = Field(max_length=1000)


@router.patch('/me/view-preferences')
def update_preferences(body: Preferences, user: LeadAdmin):
    updated = 0
    with tenant_session(user.tenant_id) as session:
        for item in body.preferences:
            if item.hidden is None and item.sortOrder is None:
                continue
            params = dict(tenant=user.tenant_id, user=user.user_id, scope=body.scope, view=item.viewId,
                hidden=item.hidden, position=item.sortOrder)
            if item.viewId is not None and not session.execute(text('SELECT id FROM saved_view WHERE tenant_id=:tenant AND id=:view'), params).first():
                raise HTTPException(404, 'Saved view not found')
            conflict = '(user_id,scope) WHERE view_id IS NULL' if item.viewId is None else '(user_id,view_id) WHERE view_id IS NOT NULL'
            session.execute(text(f'''INSERT INTO user_view_preference (tenant_id,user_id,view_id,scope,hidden,sort_order)
                VALUES (:tenant,:user,:view,:scope,COALESCE(CAST(:hidden AS boolean),false),COALESCE(CAST(:position AS integer),0))
                ON CONFLICT {conflict} DO UPDATE SET hidden=COALESCE(CAST(:hidden AS boolean),user_view_preference.hidden),
                sort_order=COALESCE(CAST(:position AS integer),user_view_preference.sort_order),updated_at=NOW()'''), params)
            updated += 1
    return {'ok': True, 'updated': updated}
