import json
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .catalog import rows

router=APIRouter(prefix='/api/lead-management/views',tags=['Lead Management views'])
Scope=Literal['pipeline_list','enrollments_list','learners_list','batches_list','cases_list']
SCOPES={'pipeline_list','enrollments_list','learners_list','batches_list','cases_list'}
COLUMNS='''id,tenant_id AS "tenantId",(SELECT u.id FROM app_user u WHERE u.tenant_id=saved_view.tenant_id AND u.party_id=saved_view.owner_id LIMIT 1) AS "ownerId",
    scope,name,visibility,filter,columns,created_at AS "createdAt",updated_at AS "updatedAt"'''


def user_party(session,user):
    party=session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:user'),dict(tenant=user.tenant_id,user=user.user_id))
    if not party:
        raise HTTPException(403,'CRM user is unavailable')
    return party


class ViewPatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name:str|None=Field(default=None,min_length=1,max_length=80)
    filter:dict|None=None
    columns:list[str]|None=Field(default=None,max_length=200)
    # Locked at creation, retained here solely for old clients that resend them.
    visibility:Literal['personal','shared']|None=None
    scope:Scope|None=None

    @field_validator('name')
    @classmethod
    def name_not_null(cls,value):
        if value is None:raise ValueError('Name cannot be null')
        return value

    @field_validator('filter')
    @classmethod
    def bounded_filter(cls,value):
        if len(json.dumps(value))>200000:raise ValueError('Filter is too large')
        return value


class ViewCreate(ViewPatch):
    name:str=Field(min_length=1,max_length=80)
    scope:Scope
    visibility:Literal['personal','shared']='personal'
    filter:dict=Field(default_factory=dict)


@router.get('')
def list_views(user:LeadAdmin,scope:Scope):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        return {'views':rows(session,f"SELECT {COLUMNS} FROM saved_view WHERE tenant_id=:tenant AND scope=:scope AND (owner_id=:party OR visibility='shared') ORDER BY visibility DESC,LOWER(name)",user.tenant_id,scope=scope,party=party)}


@router.post('',status_code=201)
def create_view(body:ViewCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        params={**body.model_dump(),'filter':json.dumps(body.filter),'columns':body.columns or None,'tenant':user.tenant_id,'party':party}
        row=session.execute(text(f'''INSERT INTO saved_view (tenant_id,owner_id,scope,name,visibility,filter,columns)
            VALUES (:tenant,:party,:scope,:name,:visibility,CAST(:filter AS jsonb),CAST(:columns AS text[])) RETURNING {COLUMNS}'''),params).mappings().one()
        return {'view':dict(row)}


def editable(session,user,view_id):
    row=session.execute(text(f'SELECT {COLUMNS} FROM saved_view WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),dict(tenant=user.tenant_id,id=view_id)).mappings().first()
    if not row:raise HTTPException(404,'View not found')
    if row['scope'] not in SCOPES:raise HTTPException(409,'View has an unsupported scope')
    # Beta admin grants all CRM surface permissions, but personal views remain private.
    if row['visibility']=='personal' and str(row['ownerId'])!=user.user_id:
        raise HTTPException(403,'You can only edit your own personal views')
    return row


@router.patch('/{view_id}')
def update_view(view_id:UUID,body:ViewPatch,user:LeadAdmin):
    fields=body.model_dump(exclude_unset=True,exclude={'scope','visibility'})
    if fields.get('filter') is None:fields.pop('filter',None)
    with tenant_session(user.tenant_id) as session:
        editable(session,user,view_id)
        if not fields:return {'ok':True,'noop':True}
        params={**fields,'tenant':user.tenant_id,'id':view_id}
        sets=[]
        for column in fields:
            if column=='filter':params[column]=json.dumps(params[column]);sets.append('filter=CAST(:filter AS jsonb)')
            elif column=='columns':params[column]=params[column] or None;sets.append('columns=CAST(:columns AS text[])')
            else:sets.append('name=:name')
        row=session.execute(text(f'UPDATE saved_view SET {",".join(sets)},updated_at=NOW() WHERE tenant_id=:tenant AND id=:id RETURNING {COLUMNS}'),params).mappings().one()
        return {'view':dict(row)}


@router.delete('/{view_id}')
def delete_view(view_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        editable(session,user,view_id)
        session.execute(text('DELETE FROM saved_view WHERE tenant_id=:tenant AND id=:id'),dict(tenant=user.tenant_id,id=view_id))
    return {'ok':True}
