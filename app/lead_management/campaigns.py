"""Campaign drafts, audience snapshots, lifecycle and trigger configuration.

Scheduling queues database rows only. The delivery worker is migrated separately.
"""
import json
from datetime import datetime
from typing import Annotated,Any,Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field,StrictBool,model_validator
from sqlalchemy import text
from ..config import get_settings
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .campaign_audience import Audience,FIELDS,resolve

router=APIRouter(prefix='/api/lead-management/campaigns',tags=['Lead Management campaigns'])
BASE='''c.id,c.name,c.channel,c.content_sid AS "contentSid",c.status,c.scheduled_at AS "scheduledAt",
    c.send_rate_per_sec AS "sendRatePerSec",c.daily_cap AS "dailyCap",c.created_at AS "createdAt",
    c.started_at AS "startedAt",c.completed_at AS "completedAt",t.friendly_name AS "templateName"'''
JOIN='FROM campaign c LEFT JOIN wa_template t ON t.tenant_id=c.tenant_id AND t.content_sid=c.content_sid'
SID=r'^HX[0-9a-fA-F]{32}$'
Event=Literal['lead.created','lead.stage_changed','lead.rating_changed']


def approved(session,tenant,sid):
    state=session.scalar(text('SELECT approval_status FROM wa_template WHERE tenant_id=:tenant AND content_sid=:sid'),dict(tenant=tenant,sid=sid))
    if state!='approved':raise HTTPException(400,'Choose a synced, approved template')


def configured():
    cfg=get_settings()
    if any(not getattr(cfg,'twilio_'+key).strip() for key in ('account_sid','auth_token','sms_from','whatsapp_from','webhook_url')):raise HTTPException(503,'Twilio messaging is not configured')


@router.get('/audience-fields')
def fields(user:LeadAdmin):return dict(fields=list(FIELDS))


class PreviewBody(BaseModel):
    audience:Audience


@router.post('/preview')
def preview(body:PreviewBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=resolve(session,user.tenant_id,body.audience)
        return dict(count=len(rows),sample=rows[:10])


class CreateBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name:str=Field(min_length=1,max_length=500)
    contentSid:str=Field(pattern=SID)
    contentVariableBindings:dict[str,str]=Field(default_factory=dict,max_length=100)
    audience:Audience
    sendRatePerSec:int=Field(default=5,ge=1,le=100)
    dailyCap:int|None=Field(default=None,ge=1,le=1000000)
    scheduledAt:datetime|None=None

    @model_validator(mode='after')
    def timezone_required(self):
        if self.scheduledAt and self.scheduledAt.tzinfo is None:raise ValueError('Schedule requires a timezone')
        return self


@router.post('')
def create(body:CreateBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        approved(session,user.tenant_id,body.contentSid)
        return session.execute(text('''INSERT INTO campaign(tenant_id,name,created_by,channel,content_sid,content_variable_bindings,audience,status,scheduled_at,send_rate_per_sec,daily_cap)
            VALUES (:tenant,:name,:actor,'whatsapp',:sid,CAST(:bindings AS jsonb),CAST(:audience AS jsonb),'draft',:scheduled,:rate,:cap)
            RETURNING id,name,status,scheduled_at AS "scheduledAt"'''),dict(tenant=user.tenant_id,name=body.name,actor=user_party(session,user),sid=body.contentSid,
            bindings=json.dumps(body.contentVariableBindings),audience=body.audience.model_dump_json(),scheduled=body.scheduledAt,rate=body.sendRatePerSec,cap=body.dailyCap)).mappings().one()


@router.post('/{campaign_id}/schedule')
def schedule(campaign_id:UUID,user:LeadAdmin):
    configured()
    with tenant_session(user.tenant_id) as session:
        params=dict(tenant=user.tenant_id,id=campaign_id)
        campaign=session.execute(text('SELECT id,status,audience,content_sid FROM campaign WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),params).mappings().first()
        if not campaign:raise HTTPException(404,'Campaign not found')
        if campaign['status'] not in ('draft','scheduled'):raise HTTPException(400,'Campaign cannot be scheduled in its current state')
        approved(session,user.tenant_id,campaign['content_sid'])
        try:audience=Audience.model_validate(campaign['audience'])
        except ValueError:raise HTTPException(400,'Saved audience contains invalid filters; review the campaign') from None
        rows=resolve(session,user.tenant_id,audience)
        if not rows:raise HTTPException(400,'Audience matched 0 leads')
        inserted=0
        for start in range(0,len(rows),500):
            bindings=dict(params);values=[]
            for index,row in enumerate(rows[start:start+500]):
                bindings[f'party{index}']=row['partyId'];bindings[f'work{index}']=row['workItemId']
                values.append(f"(:tenant,:id,:party{index},:work{index},'pending')")
            inserted+=len(session.execute(text('INSERT INTO campaign_recipient(tenant_id,campaign_id,party_id,work_item_id,status) VALUES '+','.join(values)+' ON CONFLICT(campaign_id,party_id) DO NOTHING RETURNING id'),bindings).all())
        session.execute(text("UPDATE campaign SET status='scheduled',scheduled_at=COALESCE(scheduled_at,now()) WHERE tenant_id=:tenant AND id=:id"),params)
        return dict(kind='ok',inserted=inserted,matched=len(rows))


@router.get('')
def listing(user:LeadAdmin):
    counter=[]
    for alias,condition in [('totalRecipients','TRUE'),('sentCount',"status='sent'"),('deliveredCount',"status='delivered'"),('failedCount',"status='failed'"),('pendingCount',"status='pending'"),('skippedCount',"status IN ('skipped_optout','skipped_no_phone')")]:
        counter.append(f'(SELECT count(*)::int FROM campaign_recipient WHERE tenant_id=c.tenant_id AND campaign_id=c.id AND {condition}) AS "{alias}"')
    with tenant_session(user.tenant_id) as session:
        return dict(campaigns=[dict(row) for row in session.execute(text(f'SELECT {BASE},{",".join(counter)} {JOIN} WHERE c.tenant_id=:tenant ORDER BY c.created_at DESC'),dict(tenant=user.tenant_id)).mappings()])


@router.get('/triggers/list')
def triggers(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return dict(triggers=[dict(row) for row in session.execute(text('''SELECT t.id,t.name,t.event_type AS "eventType",t.condition,t.content_sid AS "contentSid",
            t.variable_bindings AS "variableBindings",t.cooldown_hours AS "cooldownHours",t.enabled,t.auto_campaign_id AS "autoCampaignId",
            t.created_at AS "createdAt",wt.friendly_name AS "templateName",
            (SELECT count(*)::int FROM campaign_trigger_fire f WHERE f.tenant_id=t.tenant_id AND f.trigger_id=t.id) AS "totalFires"
            FROM campaign_trigger t LEFT JOIN wa_template wt ON wt.tenant_id=t.tenant_id AND wt.content_sid=t.content_sid
            WHERE t.tenant_id=:tenant ORDER BY t.created_at DESC'''),dict(tenant=user.tenant_id)).mappings()])


class TriggerCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name:str=Field(min_length=1,max_length=500)
    eventType:Event
    contentSid:str=Field(pattern=SID)
    condition:dict[str,Any]=Field(default_factory=dict,max_length=30)
    variableBindings:dict[str,str]=Field(default_factory=dict,max_length=100)
    cooldownHours:int=Field(default=24,ge=0,le=720)
    enabled:StrictBool=False


@router.post('/triggers')
def create_trigger(body:TriggerCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        approved(session,user.tenant_id,body.contentSid)
        return session.execute(text('''INSERT INTO campaign_trigger(tenant_id,name,content_sid,variable_bindings,event_type,condition,cooldown_hours,enabled,created_by)
            VALUES (:tenant,:name,:sid,CAST(:bindings AS jsonb),:event,CAST(:condition AS jsonb),:cooldown,:enabled,:actor)
            RETURNING id,name,event_type AS "eventType",enabled'''),dict(tenant=user.tenant_id,name=body.name,sid=body.contentSid,
            bindings=json.dumps(body.variableBindings),event=body.eventType,condition=json.dumps(body.condition),cooldown=body.cooldownHours,enabled=body.enabled,actor=user_party(session,user))).mappings().one()


class TriggerPatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name:str|None=Field(default=None,min_length=1,max_length=500)
    condition:dict[str,Any]|None=Field(default=None,max_length=30)
    variableBindings:dict[str,str]|None=Field(default=None,max_length=100)
    cooldownHours:int|None=Field(default=None,ge=0,le=720)
    enabled:StrictBool|None=None

    @model_validator(mode='after')
    def changes(self):
        if not self.model_fields_set or any(getattr(self,key) is None for key in self.model_fields_set):raise ValueError('Provide non-null changes')
        return self


@router.patch('/triggers/{trigger_id}')
def patch_trigger(trigger_id:UUID,body:TriggerPatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=dict(tenant=user.tenant_id,id=trigger_id)
        row=session.execute(text('SELECT id,content_sid FROM campaign_trigger WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),params).mappings().first()
        if not row:raise HTTPException(404,'Trigger not found')
        if body.enabled:approved(session,user.tenant_id,row['content_sid'])
        mapping=dict(name='name',condition='condition',variableBindings='variable_bindings',cooldownHours='cooldown_hours',enabled='enabled');sets=[]
        for key,value in body.model_dump(exclude_unset=True).items():
            structured=key in ('condition','variableBindings');params[key]=json.dumps(value) if structured else value
            sets.append(mapping[key]+'='+('CAST(:'+key+' AS jsonb)' if structured else ':'+key))
        updated=session.execute(text('UPDATE campaign_trigger SET '+','.join(sets)+',updated_at=now() WHERE tenant_id=:tenant AND id=:id RETURNING id,name,event_type AS "eventType",enabled,auto_campaign_id'),params).mappings().one()
        if updated['auto_campaign_id'] and 'variableBindings' in body.model_fields_set:
            session.execute(text('UPDATE campaign SET content_variable_bindings=CAST(:bindings AS jsonb) WHERE tenant_id=:tenant AND id=:id'),dict(tenant=user.tenant_id,id=updated['auto_campaign_id'],bindings=json.dumps(body.variableBindings)))
        return {key:value for key,value in updated.items() if key!='auto_campaign_id'}


@router.delete('/triggers/{trigger_id}')
def delete_trigger(trigger_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:session.execute(text('DELETE FROM campaign_trigger WHERE tenant_id=:tenant AND id=:id'),dict(tenant=user.tenant_id,id=trigger_id))
    return dict(ok=True)


@router.get('/{campaign_id}')
def detail(campaign_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text(f'''SELECT {BASE},c.content_variable_bindings AS "contentVariableBindings",c.audience,t.variables AS "templateVariables"
            {JOIN} WHERE c.tenant_id=:tenant AND c.id=:id'''),dict(tenant=user.tenant_id,id=campaign_id)).mappings().first()
        if not row:raise HTTPException(404,'Campaign not found')
        return dict(campaign=dict(row))


@router.get('/{campaign_id}/recipients')
def recipients(campaign_id:UUID,user:LeadAdmin,status:str='',limit:Annotated[int,Query(ge=1,le=2000)]=500):
    with tenant_session(user.tenant_id) as session:
        return dict(recipients=[dict(row) for row in session.execute(text('''SELECT cr.id,cr.status,cr.error_code AS "errorCode",cr.error_message AS "errorMessage",
            cr.sent_at AS "sentAt",cr.delivered_at AS "deliveredAt",cr.queued_at AS "queuedAt",cr.resolved_variables AS "resolvedVariables",
            p.name AS "partyName",p.phone AS "partyPhone",wi.number AS "leadNumber"
            FROM campaign_recipient cr JOIN party p ON p.id=cr.party_id AND p.tenant_id=cr.tenant_id
            LEFT JOIN work_item wi ON wi.id=cr.work_item_id AND wi.tenant_id=cr.tenant_id
            WHERE cr.tenant_id=:tenant AND cr.campaign_id=:id AND (:status='' OR cr.status=:status)
            ORDER BY cr.queued_at DESC LIMIT :limit'''),dict(tenant=user.tenant_id,id=campaign_id,status=status,limit=limit)).mappings()])


@router.post('/{campaign_id}/{action}')
def transition(campaign_id:UUID,action:Literal['pause','resume','cancel'],user:LeadAdmin):
    allowed,target={'pause':(['running','scheduled'],'paused'),'resume':(['paused'],'running'),'cancel':(['draft','scheduled','running','paused'],'cancelled')}[action]
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('''UPDATE campaign SET status=:target,completed_at=CASE WHEN :target='cancelled' THEN now() ELSE completed_at END
            WHERE tenant_id=:tenant AND id=:id AND status=ANY(CAST(:allowed AS text[])) RETURNING id,status'''),dict(tenant=user.tenant_id,id=campaign_id,target=target,allowed=allowed)).mappings().first()
        if not row:raise HTTPException(400,'Campaign cannot make this transition from its current state')
        return dict(row)
