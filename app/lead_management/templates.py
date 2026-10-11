"""Existing WhatsApp template cache and Content Builder workflows."""
import json
from datetime import datetime,timezone
from typing import Annotated,Any,Literal
from fastapi import APIRouter,HTTPException,Path,Query
from pydantic import BaseModel,ConfigDict,Field,field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from .database import tenant_session
from .identity import LeadAdmin
from . import template_provider as provider

router=APIRouter(prefix='/api/lead-management/templates',tags=['Lead Management WhatsApp templates'])
ContentSid=Annotated[str,Path(pattern=r'^HX[0-9a-fA-F]{32}$')]
FIELDS='''id,content_sid AS "contentSid",friendly_name AS "friendlyName",language,category,variables,types,
    approval_status AS "approvalStatus",approval_note AS "approvalNote",synced_at AS "syncedAt"'''


def status(value):
    return {'unsubmitted':'draft','submitted':'pending','received':'pending','pending':'pending','approved':'approved','rejected':'rejected','paused':'paused'}.get(value,'unknown')


def save(tenant,item,approval):
    params=dict(tenant=tenant,sid=item['sid'],name=item['friendlyName'],language=item['language'],
        category=approval.get('category') or None if approval else None,
        variables=json.dumps(dict(names=provider.variable_names(item),samples=item['variables'])),types=json.dumps(item['types']),
        status=status(approval['status']) if approval else 'unknown',note=approval.get('rejectionReason') if approval else None)
    with tenant_session(tenant) as session:
        return dict(session.execute(text(f'''INSERT INTO wa_template(tenant_id,content_sid,friendly_name,language,category,variables,types,approval_status,approval_note,synced_at)
            VALUES (:tenant,:sid,:name,:language,:category,CAST(:variables AS jsonb),CAST(:types AS jsonb),:status,:note,now())
            ON CONFLICT(tenant_id,content_sid) DO UPDATE SET friendly_name=EXCLUDED.friendly_name,language=EXCLUDED.language,
            category=EXCLUDED.category,variables=EXCLUDED.variables,types=EXCLUDED.types,approval_status=EXCLUDED.approval_status,
            approval_note=EXCLUDED.approval_note,synced_at=now() RETURNING {FIELDS}'''),params).mappings().one())


def read(tenant,sid):
    with tenant_session(tenant) as session:
        row=session.execute(text(f'SELECT {FIELDS} FROM wa_template WHERE tenant_id=:tenant AND content_sid=:sid'),dict(tenant=tenant,sid=sid)).mappings().first()
        return dict(row) if row else None


def safe_approval(sid):
    try:return provider.fetch_approval(sid)
    except HTTPException:return None


def sync(tenant):
    # Complete provider pagination before writing; each cache row is atomic.
    items=provider.list_templates();count=errors=0
    for item in items:
        approval=safe_approval(item['sid'])
        try:save(tenant,item,approval);count+=1
        except SQLAlchemyError:errors+=1
    return dict(count=count,errors=errors)


def age(timestamp):return (datetime.now(timezone.utc)-timestamp).total_seconds() if timestamp else float('inf')


@router.get('')
def listing(user:LeadAdmin,refresh:str='',status_filter:Annotated[str,Query(alias='status',max_length=40)]=''):
    with tenant_session(user.tenant_id) as session:
        newest=session.scalar(text('SELECT max(synced_at) FROM wa_template WHERE tenant_id=:tenant'),dict(tenant=user.tenant_id))
    if refresh=='1' or age(newest)>3600:
        try:sync(user.tenant_id)
        except provider.NotConfigured:pass
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''SELECT {FIELDS} FROM wa_template WHERE tenant_id=:tenant
            AND (:status='' OR approval_status=:status) ORDER BY approval_status='approved' DESC,friendly_name ASC'''),dict(tenant=user.tenant_id,status=status_filter)).mappings().all()
        return dict(templates=[dict(row) for row in rows])


@router.post('/sync')
def synchronize(user:LeadAdmin):return dict(ok=True,**sync(user.tenant_id))


@router.get('/{content_sid}')
def detail(content_sid:ContentSid,user:LeadAdmin):
    row=read(user.tenant_id,content_sid)
    if not row or age(row['syncedAt'])>(900 if row['approvalStatus']=='pending' else 3600):
        try:
            fresh=provider.fetch_template(content_sid)
            if fresh:row=save(user.tenant_id,fresh,safe_approval(content_sid))
        except provider.NotConfigured:pass
    if not row:raise HTTPException(404,'Template not found')
    return dict(template=row)


class CreateBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    friendlyName:str=Field(min_length=1,max_length=500)
    language:str=Field(default='en',min_length=2,max_length=20)
    types:dict[str,Any]=Field(min_length=1)
    variables:dict[str,str]=Field(default_factory=dict,max_length=100)

    @field_validator('types')
    @classmethod
    def bounded_types(cls,value):
        if len(json.dumps(value))>200000:raise ValueError('Template content is too large')
        return value


@router.post('')
def create(body:CreateBody,user:LeadAdmin):
    item=provider.create_template(dict(friendly_name=body.friendlyName,language=body.language,types=body.types,variables=body.variables))
    return dict(template=save(user.tenant_id,item,dict(status='unsubmitted')))


class SubmitBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    category:Literal['MARKETING','UTILITY','AUTHENTICATION']
    name:str=Field(min_length=1,max_length=512,pattern=r'^[a-z0-9_]+$')

    @field_validator('category',mode='before')
    @classmethod
    def uppercase(cls,value):return value.upper() if isinstance(value,str) else value


@router.post('/{content_sid}/submit')
def submit(content_sid:ContentSid,body:SubmitBody,user:LeadAdmin):
    # Resolve and validate the template before causing the provider-side change.
    fresh=provider.fetch_template(content_sid)
    if not fresh:raise HTTPException(404,'Template not found')
    approval=provider.submit(content_sid,body.category,body.name)
    return dict(template=save(user.tenant_id,fresh,approval),approval=approval)
