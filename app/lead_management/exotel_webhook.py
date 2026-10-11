"""Provider-verified call events and persisted delayed recording retrieval."""
import asyncio
import ipaddress
import json
import re
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from urllib.parse import parse_qsl,urlsplit

from fastapi import APIRouter,HTTPException,Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import text
from .database import tenant_session,default_tenant
from .inbox_send import target_for_phone
from .website_chat import allow,json_body
from . import exotel_provider as provider

router=APIRouter(prefix='/api/lead-management/webhooks/exotel',tags=['Lead Management call events'])
TERMINAL={'completed','busy','failed','no-answer','canceled'}


def phone(value):
    raw=str(value or '').strip();digits=re.sub(r'\D','',raw)
    if not raw.startswith('+'):
        if len(digits)==13 and digits.startswith('091'):digits=digits[1:]
        elif len(digits)==11 and digits[0]=='0' and digits[1] in '6789':digits='91'+digits[1:]
        elif len(digits)==10 and digits[0] in '6789':digits='91'+digits
    return '+'+digits if 8<=len(digits)<=15 else None


def recording(value):
    if not isinstance(value,str) or len(value)>4096:return None
    try:
        p=urlsplit(value)
        if p.scheme!='https' or p.username or p.password or p.port not in (None,443):return None
        if p.hostname=='recordings.exotel.com' or p.hostname=='exotelrecordings.s3.amazonaws.com':return value
        if re.fullmatch(r's3[.-][a-z0-9-]+\.amazonaws\.com',p.hostname or '') and p.path.startswith('/exotelrecordings/'):return value
    except ValueError:pass
    return None


def attach(session,tenant,msg,sid,url,duration):
    params=dict(tenant=tenant,msg=msg,sid=sid,url=url,duration=duration)
    existing=session.scalar(text('''SELECT a.id FROM tw_message_media mm JOIN media_asset a ON a.id=mm.asset_id
        WHERE mm.message_id=:msg AND a.tenant_id=:tenant AND a.source='exotel_recording' LIMIT 1'''),params)
    if not existing:
        asset=session.scalar(text('''INSERT INTO media_asset(tenant_id,filename,content_type,size_bytes,blob_url,is_library,source,provider_hosted)
            VALUES (:tenant,:filename,'audio/mpeg',0,:url,false,'exotel_recording',true) RETURNING id'''),dict(params,filename='call-'+sid+'.mp3'))
        ordinal=session.scalar(text('SELECT COALESCE(max(ordinal),-1)+1 FROM tw_message_media WHERE message_id=:msg'),params)
        session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:msg,:asset,:ordinal)'),dict(params,asset=asset,ordinal=ordinal))
    session.execute(text('''UPDATE tw_call_event SET recording_url=:url,duration_seconds=COALESCE(:duration,duration_seconds)
        WHERE tenant_id=:tenant AND tw_message_id=:msg AND recording_url IS NULL'''),params)
    session.execute(text("UPDATE tw_message SET raw_payload=COALESCE(raw_payload,'{}'::jsonb)-'exotelBackfill' WHERE tenant_id=:tenant AND id=:msg"),params)


def process(tenant,call):
    cfg=provider.configured();sid=call['Sid'];direction=call.get('Direction');status=str(call.get('Status') or '').lower()
    from_phone=phone(call.get('From'));to_phone=phone(call.get('To'));virtual=phone(cfg.exotel_virtual_number)
    try:duration=max(0,min(86400,int(call.get('Details',{}).get('ConversationDuration') or call.get('Duration') or 0)))
    except (ValueError,TypeError,AttributeError):duration=None
    url=recording(call.get('RecordingUrl'));event='terminal' if status in TERMINAL else 'answered' if status in ('in-progress','answered') else 'inbound'
    params=dict(tenant=tenant,sid=sid)
    with tenant_session(tenant) as session:
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,7097))'),dict(key=tenant+':'+sid))
        row=session.execute(text("SELECT id,direction,status,raw_payload FROM tw_message WHERE tenant_id=:tenant AND provider_message_id=:sid AND channel='voice' FOR UPDATE"),params).mappings().first()
        if not row:
            if direction!='inbound' or not from_phone or virtual not in (to_phone,phone(call.get('PhoneNumberSid'))):return False
            user=SimpleNamespace(tenant_id=tenant,user_id=None)
            target=target_for_phone(session,user,from_phone)
            conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,'voice',:unlinked)
                ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET is_unlinked=EXCLUDED.is_unlinked RETURNING id'''),dict(params,party=target['party_id'],unlinked=not target['work_item_id']))
            msg=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,provider_message_id,status,raw_payload)
                VALUES (:tenant,:conv,'inbound','voice','message',:sender,:recipient,'',:sid,'received',jsonb_build_object('origin','exotel_verified')) RETURNING id'''),dict(params,conv=conv,sender=from_phone,recipient=to_phone or virtual))
            session.execute(text("UPDATE tw_conversation SET last_message_text='Inbound call',last_message_at=now(),last_inbound_at=now(),unread_count=unread_count+1,updated_at=now() WHERE tenant_id=:tenant AND id=:conv"),dict(params,conv=conv))
            if target['work_item_id']:
                actor=session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'),params)
                if not actor:raise HTTPException(503,'System actor is not configured')
                session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,channel,verb,detail,tag,payload)
                    VALUES (:tenant,:work,:party,'system',:actor,'Contact','voice','Call','Inbound call','auto',jsonb_build_object('channel','voice','direction','inbound'))'''),dict(params,actor=actor,work=target['work_item_id'],party=target['party_id']))
            session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),dict(params,party=target['party_id']))
            for channel in ('calls','sms','whatsapp'):
                session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) SELECT :tenant,:party,:channel,true,'inbound_call'
                    WHERE NOT EXISTS(SELECT 1 FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel AND valid_to IS NULL)'''),dict(params,party=target['party_id'],channel=channel))
            row=dict(id=msg,direction='inbound',status='received',raw_payload={})
        params['msg']=row['id']
        terminal_exists=session.scalar(text("SELECT 1 FROM tw_call_event WHERE tenant_id=:tenant AND tw_message_id=:msg AND event_type='terminal'"),params)
        if row['direction']=='outbound' and not terminal_exists:
            mapped='delivered' if status in ('completed','in-progress','answered') else 'failed' if status in TERMINAL else row['status']
            session.execute(text("UPDATE tw_message SET status=:status,delivered_at=CASE WHEN :status='delivered' THEN COALESCE(delivered_at,now()) ELSE delivered_at END WHERE tenant_id=:tenant AND id=:msg"),dict(params,status=mapped))
        safe=dict(Status=status,Direction=direction,From=from_phone,To=to_phone,verified=True)
        session.execute(text('''INSERT INTO tw_call_event(tenant_id,tw_message_id,call_sid,event_type,status,duration_seconds,recording_url,raw)
            VALUES (:tenant,:msg,:sid,:event,:status,:duration,:url,CAST(:raw AS jsonb)) ON CONFLICT(tw_message_id,event_type) DO NOTHING'''),
            dict(params,event=event,status=status,duration=duration,url=url,raw=json.dumps(safe)))
        if url:attach(session,tenant,row['id'],sid,url,duration)
        elif not (row['raw_payload'] or {}).get('exotelBackfill'):
            session.execute(text("UPDATE tw_message SET raw_payload=COALESCE(raw_payload,'{}'::jsonb)||jsonb_build_object('exotelBackfill',CAST(:pending AS jsonb)) WHERE tenant_id=:tenant AND id=:msg"),
                dict(params,pending=json.dumps(dict(attempt=0,nextAt=(datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat()))))
    return True


def handle_sid(sid):
    call=provider.details(sid)
    if call:process(default_tenant(),call)


async def callback(request:Request):
    cfg=provider.configured();ip=request.client.host if request.client else ''
    if cfg.exotel_allowed_ips.strip():
        try:allowed=any(ipaddress.ip_address(ip) in ipaddress.ip_network(entry.strip(),strict=False) for entry in cfg.exotel_allowed_ips.split(','))
        except ValueError:allowed=False
        if not allowed:raise HTTPException(403,'Call source is not allowed')
    if not allow('exotel:'+ip,120):raise HTTPException(429,'Too many call events')
    params=dict(request.query_params)
    if request.method=='POST':
        content=request.headers.get('content-type','').split(';')[0].lower()
        if content=='application/json':params.update(await json_body(request,65536))
        elif content=='application/x-www-form-urlencoded':
            data=bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data)>65536:raise HTTPException(413,'Call event too large')
            try:params.update(dict(parse_qsl(data.decode(),max_num_fields=100)))
            except (ValueError,UnicodeError):raise HTTPException(400,'Invalid call event') from None
        else:raise HTTPException(415,'Unsupported call event')
    sid=params.get('CallSid')
    if not isinstance(sid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',sid):return Response(status_code=200)
    await run_in_threadpool(handle_sid,sid)
    return Response(status_code=200)


for path in ('status','inbound'):
    for method in ('GET','POST'):
        router.add_api_route('/'+path,callback,methods=[method],operation_id='exotel_'+path+'_'+method.lower())


def recording_tick():
    tenant=default_tenant();now=datetime.now(timezone.utc)
    for _ in range(10):
        with tenant_session(tenant) as session:
            row=session.execute(text('''SELECT id,provider_message_id,raw_payload->'exotelBackfill' AS pending FROM tw_message
                WHERE tenant_id=:tenant AND channel='voice' AND raw_payload ? 'exotelBackfill'
                AND (raw_payload->'exotelBackfill'->>'attempt')::int<3 AND (raw_payload->'exotelBackfill'->>'nextAt')::timestamptz<=now()
                ORDER BY sent_at FOR UPDATE SKIP LOCKED LIMIT 1'''),dict(tenant=tenant)).mappings().first()
            if not row:return
            pending=row['pending'];pending['attempt']+=1
            pending['nextAt']=(now+timedelta(seconds=210 if pending['attempt']==1 else 300)).isoformat()
            session.execute(text("UPDATE tw_message SET raw_payload=jsonb_set(raw_payload,'{exotelBackfill}',CAST(:pending AS jsonb)) WHERE tenant_id=:tenant AND id=:id"),dict(tenant=tenant,id=row['id'],pending=json.dumps(pending)))
        try:
            call=provider.details(row['provider_message_id'])
            if call:process(tenant,call)
        except Exception:pass  # Persisted attempts remain bounded and survive process restarts.


async def recording_worker():
    while True:
        await asyncio.sleep(30)
        try:
            provider.configured()
            await run_in_threadpool(recording_tick)
        except Exception:pass
