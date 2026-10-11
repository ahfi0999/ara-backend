"""Click-to-call with consent checks and a durable attempt before provider I/O."""
import re
from collections import OrderedDict
from threading import Lock
from time import monotonic

from fastapi import APIRouter,HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .lead_edit import compose_phone
from . import exotel_provider as provider

router=APIRouter(prefix='/api/lead-management/exotel',tags=['Lead Management calls'])
_hits=OrderedDict()
_lock=Lock()


def reserve(key):
    now=monotonic()
    with _lock:
        for stale in list(_hits):
            if not _hits[stale] or now-_hits[stale][-1]>=60:del _hits[stale]
        hits=[t for t in _hits.get(key,[]) if now-t<60]
        if len(hits)>=30:raise HTTPException(429,'Too many call attempts; wait a minute',headers={'Retry-After':'60'})
        if key not in _hits and len(_hits)>=10000:raise HTTPException(429,'Calling is busy; wait a minute')
        _hits[key]=hits+[now]


class CallBody(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    to:str=Field(min_length=1,max_length=200)


def failure(code,detail):
    raise HTTPException(400,detail={'code':code,'message':detail})


def resolve_target(session,tenant,target):
    params=dict(tenant=tenant,target=target)
    if re.fullmatch(r'\+?\d[\d\s\-()]*',target):
        phone=provider.e164(target)
        if not phone:return None
        params.update(phone=phone,digits=phone[1:])
        row=session.execute(text(r'''SELECT p.id AS party_id,p.phone,p.phone_country_code,
            (SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=p.id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
            FROM party p WHERE p.tenant_id=:tenant AND p.merged_into_party_id IS NULL AND (
                EXISTS(SELECT 1 FROM contact_point cp WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind IN ('phone','whatsapp') AND cp.value=:phone AND cp.valid_to IS NULL)
                OR regexp_replace(coalesce(p.phone,''),'\D','','g')=:digits
                OR regexp_replace(coalesce(p.phone_country_code,''),'\D','','g')||regexp_replace(coalesce(p.phone,''),'\D','','g')=:digits)
            ORDER BY p.created_at ASC LIMIT 1'''),params).mappings().first()
        # A new phone has no calls consent. Do not create an orphan contact for
        # an attempt that cannot pass the existing application consent gate.
        if not row:failure('no_consent','This contact has not opted in for calls (no_consent)')
        return dict(row,full_phone=phone)
    row=session.execute(text('''SELECT w.id AS work_item_id,w.party_id,p.phone,p.phone_country_code
        FROM work_item w JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id
        WHERE w.tenant_id=:tenant AND w.number=:target AND w.type='lead' AND p.merged_into_party_id IS NULL LIMIT 1'''),params).mappings().first()
    return dict(row,full_phone=compose_phone(row['phone_country_code'],row['phone'])) if row else None


@router.post('/call')
def call(body:CallBody,user:LeadAdmin):
    reserve(user.tenant_id+':'+user.user_id)
    cfg=provider.configured()
    try:
        with tenant_session(user.tenant_id) as session:
            target=resolve_target(session,user.tenant_id,body.to)
            if not target:failure('unknown_target','Unknown lead or invalid phone')
            if not target['full_phone']:failure('no_phone','This lead has no valid phone number')
            params=dict(tenant=user.tenant_id,user=user.user_id,party=target['party_id'])
            advisor=session.execute(text('SELECT phone,name FROM app_user WHERE tenant_id=:tenant AND id=:user'),params).mappings().one()
            raw=(advisor['phone'] or '').strip()
            agent=provider.e164(raw or cfg.exotel_fallback_agent_number)
            fallback=not raw and bool(agent)
            if not agent:failure('no_advisor_phone','Set a phone number in your Advisor profile or configure the team call desk')
            consent=session.scalar(text("SELECT opt_in FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel='calls' AND valid_to IS NULL"),params)
            if consent is not True:failure('no_consent','This lead has not opted in for calls ('+('opt_out' if consent is False else 'no_consent')+')')
            actor=user_party(session,user)
            conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,'voice',:unlinked)
                ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET updated_at=now() RETURNING id'''),dict(params,unlinked=target['work_item_id'] is None))
            message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,from_number,to_number,body,status,sender_user_id,raw_payload)
                VALUES (:tenant,:conv,'outbound','voice',:sender,:recipient,'','queued',:actor,jsonb_build_object('nativeAttempt',true)) RETURNING id'''),
                dict(params,conv=conv,sender=provider.e164(cfg.exotel_virtual_number),recipient=target['full_phone'],actor=actor))
    except HTTPException as exc:
        if isinstance(exc.detail,dict):return JSONResponse(status_code=exc.status_code,content=dict(error=exc.detail['message'],code=exc.detail['code']))
        raise
    result=provider.initiate(cfg,agent,target['full_phone'],target['work_item_id'])
    # Network I/O runs after the queued attempt commits. A later database
    # failure cannot erase evidence of a potentially initiated phone call.
    try:
        with tenant_session(user.tenant_id) as session:
            params=dict(tenant=user.tenant_id,message=message,conv=conv,sid=result.call_sid,code=result.error_code,error=result.error_message,
                status='sent' if result.ok else 'queued' if result.uncertain else 'failed')
            session.execute(text('''UPDATE tw_message SET provider_message_id=:sid,status=:status,error_code=:code,error_message=:error
                WHERE tenant_id=:tenant AND id=:message'''),params)
            detail=('Call started via team call desk' if fallback else 'Call started') if result.ok else ('Call status unconfirmed' if result.uncertain else 'Call failed')
            if result.ok:session.execute(text('UPDATE tw_conversation SET last_message_text=:detail,last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:conv'),dict(params,detail=detail))
            if target['work_item_id']:
                session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,payload)
                    VALUES (:tenant,:work,:party,'user',:actor,:name,'Call',:detail,'you','{"kind":"twilio_message","channel":"voice","direction":"outbound"}'::jsonb)'''),
                    dict(params,work=target['work_item_id'],party=target['party_id'],actor=actor,name=advisor['name'] or user.name or 'You',detail=detail))
    except Exception:
        raise HTTPException(503,'Call status could not be saved. Check call history before trying again.') from None
    return dict(kind='ok',conversationId=str(conv),messageId=str(message),callSid=result.call_sid,exotelOk=result.ok,
        errorCode=result.error_code,errorMessage=result.error_message,usingFallback=fallback)
