"""Tenant-scoped workspace feeds, message templates and personal leave records."""
import json
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .catalog import rows
from .views import user_party

router=APIRouter(prefix='/api/lead-management',tags=['Lead Management workspace'])
GROUPS=json.loads(Path(__file__).with_name('permission_catalog.json').read_text(encoding='utf-8'))


@router.get('/groups')
def groups(user:LeadAdmin):
    # Roles are managed in the LMS admin; this preserves the existing read-only catalog.
    return GROUPS


@router.get('/activity')
def activity(user:LeadAdmin,limit:int=Query(default=10,ge=1,le=500)):
    with tenant_session(user.tenant_id) as session:
        feed=rows(session,'''SELECT a.id,a.actor_type AS "actorType",a.actor_name AS "actorName",a.verb,a.detail,a.tag,
            a.icon_key AS "iconKey",a.icon_bg AS "iconBg",a.icon_stroke AS "iconStroke",a.payload,a.ts,wi.number AS "workItemNumber"
            FROM activity a LEFT JOIN work_item wi ON wi.id=a.work_item_id AND wi.tenant_id=a.tenant_id
            WHERE a.tenant_id=:tenant AND a.tag IN ('auto','sent','need') ORDER BY a.ts DESC LIMIT :limit''',user.tenant_id,limit=limit)
        return {'feed':feed}


TEMPLATE='id,title,body,created_at AS "createdAt",updated_at AS "updatedAt"'


class MessageTemplate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    title:str=Field(min_length=1,max_length=120)
    body:str=Field(min_length=1,max_length=4000)


@router.get('/message-templates')
def message_templates(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'templates':rows(session,f'SELECT {TEMPLATE} FROM message_template WHERE tenant_id=:tenant ORDER BY LOWER(title)',user.tenant_id)}


@router.post('/message-templates',status_code=201)
def create_template(body:MessageTemplate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        actor=user_party(session,user)
        row=session.execute(text(f'''INSERT INTO message_template (tenant_id,title,body,created_by_party_id)
            VALUES (:tenant,:title,:body,:actor) RETURNING {TEMPLATE}'''),{**body.model_dump(),'tenant':user.tenant_id,'actor':actor}).mappings().one()
        return {'ok':True,'template':dict(row)}


@router.patch('/message-templates/{template_id}')
def update_template(template_id:UUID,body:MessageTemplate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text(f'UPDATE message_template SET title=:title,body=:body,updated_at=NOW() WHERE tenant_id=:tenant AND id=:id RETURNING {TEMPLATE}'),
            {**body.model_dump(),'tenant':user.tenant_id,'id':template_id}).mappings().first()
        if not row:raise HTTPException(404,'Template not found')
        return {'ok':True,'template':dict(row)}


@router.delete('/message-templates/{template_id}')
def delete_template(template_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('DELETE FROM message_template WHERE tenant_id=:tenant AND id=:id RETURNING id'),dict(tenant=user.tenant_id,id=template_id)).first()
        if not row:raise HTTPException(404,'Template not found')
    return {'ok':True}


LEAVE='''id,(SELECT u.id FROM app_user u WHERE u.tenant_id=leave_day.tenant_id AND u.party_id=leave_day.user_id LIMIT 1) AS "userId",
    date,kind,half_day AS "halfDay",note,created_at AS "createdAt"'''
Kind=Literal['sick','personal','vacation','wfh','holiday']
Half=Literal['full','am','pm']


class LeavePatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    kind:Kind|None=None
    halfDay:Half|None=None
    note:str|None=Field(default=None,max_length=10000)


class LeaveCreate(LeavePatch):
    date:date
    kind:Kind
    halfDay:Half='full'


@router.get('/leaves')
def leaves(user:LeadAdmin,userId:UUID|None=None,from_date:Annotated[date|None,Query(alias='from')]=None,to:date|None=None):
    with tenant_session(user.tenant_id) as session:
        party=session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:user'),dict(tenant=user.tenant_id,user=str(userId) if userId else user.user_id))
        if not party:return {'leaves':[]}
        sql=f'SELECT {LEAVE} FROM leave_day WHERE tenant_id=:tenant AND user_id=:party'
        sql+=' AND date BETWEEN :from_date AND :to ORDER BY date' if from_date and to else ' ORDER BY date DESC LIMIT 100'
        return {'leaves':rows(session,sql,user.tenant_id,party=party,from_date=from_date,to=to)}


@router.post('/leaves',status_code=201)
def create_leave(body:LeaveCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        row=session.execute(text(f'''INSERT INTO leave_day (tenant_id,user_id,date,kind,half_day,note) VALUES (:tenant,:party,:date,:kind,:halfDay,:note)
            ON CONFLICT (user_id,date) DO UPDATE SET kind=EXCLUDED.kind,half_day=EXCLUDED.half_day,note=EXCLUDED.note RETURNING {LEAVE}'''),
            {**body.model_dump(),'tenant':user.tenant_id,'party':party}).mappings().one()
        return {'leave':dict(row)}


@router.patch('/leaves/{leave_id}')
def update_leave(leave_id:UUID,body:LeavePatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        params={**body.model_dump(),'tenant':user.tenant_id,'party':party,'id':leave_id}
        owner=session.scalar(text('SELECT user_id FROM leave_day WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),params)
        if owner is None:raise HTTPException(404,'Leave not found')
        if owner!=party:raise HTTPException(403,'Not your leave')
        row=session.execute(text(f'''UPDATE leave_day SET kind=COALESCE(:kind,kind),half_day=COALESCE(:halfDay,half_day),note=COALESCE(:note,note)
            WHERE tenant_id=:tenant AND id=:id AND user_id=:party RETURNING {LEAVE}'''),params).mappings().one()
        return {'leave':dict(row)}


@router.delete('/leaves/{leave_id}')
def delete_leave(leave_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        found=session.execute(text('DELETE FROM leave_day WHERE tenant_id=:tenant AND id=:id AND user_id=:party RETURNING id'),dict(tenant=user.tenant_id,id=leave_id,party=party)).first()
        if not found:raise HTTPException(404,'Leave not found')
    return {'ok':True}
