"""Tenant-scoped Slack notification rules, selected-rule tests and delivery history."""
import json
import re
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field,StrictBool,field_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from . import notifications

router=APIRouter(prefix='/api/lead-management/integrations/slack',tags=['Lead Management Slack rules'])
EventType=Literal['lead.created','case.opened','case.closed']
FIELDS='''id,tenant_id AS "tenantId",name,event_type AS "eventType",enabled,filter,webhook_url AS "webhookUrl",channel,template,created_at AS "createdAt",updated_at AS "updatedAt"'''


def webhook(value):
    if value and not re.fullmatch(r'https://hooks\.slack\.com/services/[A-Z0-9]+/[A-Z0-9]+/[A-Za-z0-9]+',value):
        raise ValueError('Provide a Slack incoming webhook URL')
    return value or None


class RulePatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name:str|None=Field(default=None,min_length=1,max_length=80)
    eventType:EventType|None=None
    enabled:StrictBool|None=None
    filter:dict|None=None
    webhookUrl:str|None=Field(default=None,max_length=2000)
    channel:str|None=Field(default=None,max_length=300)
    template:str|None=Field(default=None,max_length=20000)

    @field_validator('webhookUrl')
    @classmethod
    def valid_webhook(cls,value):return webhook(value)

    @field_validator('name','eventType','enabled')
    @classmethod
    def not_null(cls,value):
        if value is None:raise ValueError('Field cannot be null')
        return value

    @field_validator('filter')
    @classmethod
    def bounded_filter(cls,value):
        if len(json.dumps(value))>50000:raise ValueError('Filter is too large')
        return value


class RuleCreate(RulePatch):
    name:str=Field(min_length=1,max_length=80)
    eventType:EventType
    webhookUrl:str|None=Field(max_length=2000)
    enabled:StrictBool=True
    filter:dict|None=Field(default_factory=dict)


@router.get('/rules')
def rules(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'rules':session.execute(text(f'SELECT {FIELDS} FROM slack_rule WHERE tenant_id=:tenant ORDER BY LOWER(name)'),dict(tenant=user.tenant_id)).mappings().all()}


@router.post('/rules',status_code=201)
def create(body:RuleCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=dict(body.model_dump(),tenant=user.tenant_id)
        params['filter']=json.dumps(body.filter or {})
        return {'rule':session.execute(text(f'''INSERT INTO slack_rule(tenant_id,name,event_type,enabled,filter,webhook_url,channel,template)
            VALUES (:tenant,:name,:eventType,:enabled,CAST(:filter AS jsonb),:webhookUrl,:channel,:template) RETURNING {FIELDS}'''),params).mappings().one()}


@router.patch('/rules/{rule_id}')
def edit(rule_id:UUID,body:RulePatch,user:LeadAdmin):
    fields=body.model_dump(exclude_unset=True)
    with tenant_session(user.tenant_id) as session:
        params=dict(tenant=user.tenant_id,id=rule_id)
        if not session.scalar(text('SELECT id FROM slack_rule WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),params):raise HTTPException(404,'Rule not found')
        if not fields:return {'ok':True,'noop':True}
        columns={'eventType':'event_type','webhookUrl':'webhook_url'}
        if 'filter' in fields:fields['filter']=json.dumps(fields['filter'] or {})
        sets=[f"{columns.get(key,key)}="+('CAST(:filter AS jsonb)' if key=='filter' else ':'+key) for key in fields]
        return {'rule':session.execute(text(f'UPDATE slack_rule SET '+','.join(sets)+f',updated_at=now() WHERE tenant_id=:tenant AND id=:id RETURNING {FIELDS}'),dict(**params,**fields)).mappings().one()}


@router.delete('/rules/{rule_id}')
def delete(rule_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        if not session.scalar(text('DELETE FROM slack_rule WHERE tenant_id=:tenant AND id=:id RETURNING id'),dict(tenant=user.tenant_id,id=rule_id)):raise HTTPException(404,'Rule not found')
    return {'ok':True}


def test_payload(event):
    empty='00000000-0000-0000-0000-000000000000'
    if event=='lead.created':return dict(leadId=empty,number='LEAD-TEST',name='Test Lead',email='test@example.com',phone=None,city='Hyderabad',program='Data Engineering',source='web',sourceLabel='Website form',advisorName='You (test send)',stage='new',score=75,heat='hot',rating='new lead')
    if event=='case.opened':return dict(caseId=empty,number='CSE-TEST',subject='Test case from admin → integrations',category='billing',priority=3,requesterName='Test Requester',requesterEmail='test@example.com',requesterKind='external',assigneeName=None)
    return dict(caseId=empty,number='CSE-TEST',subject='Test case (closed)',resolution='Resolved by test send.',resolutionCode='fixed',closedByName='You (test send)')


@router.post('/rules/{rule_id}/test')
def test_rule(rule_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        event=session.scalar(text('SELECT event_type FROM slack_rule WHERE tenant_id=:tenant AND id=:id'),dict(tenant=user.tenant_id,id=rule_id))
        if not event:raise HTTPException(404,'Rule not found')
    if event not in ('lead.created','case.opened','case.closed'):raise HTTPException(409,'Unsupported event type')
    deliveries=notifications.emit_event(user.tenant_id,event,test_payload(event),rule_id=rule_id)
    return {'ok':True,'lastDelivery':deliveries[-1] if deliveries else None}


@router.get('/deliveries')
def deliveries(user:LeadAdmin,limit:int=Query(default=50,ge=1,le=200)):
    with tenant_session(user.tenant_id) as session:
        return {'deliveries':session.execute(text('''SELECT id,rule_id AS "ruleId",event_type AS "eventType",status,http_status AS "httpStatus",response,context,sent_at AS "sentAt"
            FROM slack_delivery_log WHERE tenant_id=:tenant ORDER BY sent_at DESC LIMIT :limit'''),dict(tenant=user.tenant_id,limit=limit)).mappings().all()}
