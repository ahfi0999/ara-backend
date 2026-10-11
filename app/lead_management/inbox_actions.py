"""Internal inbox annotations and assignment; none of these actions sends messages."""
import json
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .notes import activity
from .inbox_reads import context,parameters

router=APIRouter(prefix='/api/lead-management/twilio/conversations',tags=['Lead Management inbox'])
LABELS=dict(connected='Call completed',no_answer='No answer',busy='Busy',voicemail='Left voicemail',wrong_number='Wrong number',not_interested='Marked not interested')


@router.post('/{conversation_id}/read')
def mark_read(conversation_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        context(session,user,conversation_id)
        session.execute(text('UPDATE tw_conversation SET unread_count=0,updated_at=now() WHERE tenant_id=:tenant AND id=:id'),parameters(user,id=conversation_id))
    return dict(ok=True)


class NoteBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    body:str=Field(min_length=1,max_length=200000)


@router.post('/{conversation_id}/notes',status_code=201)
def note(conversation_id:UUID,body:NoteBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        conv=context(session,user,conversation_id)
        message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,status,sender_user_id,sent_at)
            VALUES (:tenant,:id,'outbound',:channel,'note',:body,'sent',:actor,now()) RETURNING id'''),parameters(user,id=conversation_id,channel=conv['channel'],body=body.body,actor=user_party(session,user)))
        if conv['work_item_id']:
            activity(session,user,dict(id=conv['work_item_id'],party_id=conv['party_id']),'Internal note',body.body,
                dict(kind='note',source='inbox',conversationId=str(conversation_id),byUserId=user.user_id))
    return dict(ok=True,id=message)


class CallBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    outcome:Literal['connected','no_answer','busy','voicemail','wrong_number','not_interested']
    notes:str|None=Field(default=None,max_length=200000)
    direction:Literal['inbound','outbound']='outbound'
    durationSec:int|None=Field(default=None,ge=0,le=86400)


def call_summary(body):
    parts=[LABELS[body.outcome]]
    if body.durationSec:
        minutes,seconds=divmod(body.durationSec,60)
        parts.append(f'{minutes}m {seconds}s' if minutes else f'{seconds}s')
    if body.notes:parts.append(body.notes)
    return ' · '.join(parts)


@router.post('/{conversation_id}/calls',status_code=201)
def call_log(conversation_id:UUID,body:CallBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        conv=context(session,user,conversation_id);summary=call_summary(body)
        meta=dict(outcome=body.outcome,durationSec=body.durationSec,direction=body.direction)
        message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,body,meta,status,sender_user_id,sent_at)
            VALUES (:tenant,:id,:direction,:channel,'call_log',:body,CAST(:meta AS jsonb),'sent',:actor,now()) RETURNING id'''),
            parameters(user,id=conversation_id,direction=body.direction,channel=conv['channel'],body=body.notes,meta=json.dumps(meta),actor=user_party(session,user)))
        session.execute(text('UPDATE tw_conversation SET last_message_text=:summary,last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:id'),parameters(user,id=conversation_id,summary=summary))
        if conv['work_item_id']:
            activity(session,user,dict(id=conv['work_item_id'],party_id=conv['party_id']),'Call logged',summary,
                dict(kind='call_log',source='inbox',conversationId=str(conversation_id),byUserId=user.user_id,**meta))
    return dict(ok=True,id=message)


class AssignBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    userId:UUID|None=None


@router.post('/{conversation_id}/assign')
def assign(conversation_id:UUID,body:AssignBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        context(session,user,conversation_id);party=None
        if body.userId:
            party=session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:id AND active=true'),dict(tenant=user.tenant_id,id=body.userId))
            if not party:raise HTTPException(404,'Active user not found')
        session.execute(text('UPDATE tw_conversation SET assigned_user_id=:party,updated_at=now() WHERE tenant_id=:tenant AND id=:id'),parameters(user,id=conversation_id,party=party))
    return dict(ok=True)
