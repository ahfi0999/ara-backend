"""Signed, bounded, idempotent inbound messages and delivery callbacks."""
import base64
import hashlib
import hmac
import json
import re
from collections import OrderedDict
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from urllib.parse import parse_qsl

from fastapi import APIRouter,HTTPException,Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import text

from ..lead_connection_store import get_settings
from .database import tenant_session,default_tenant
from .inbox_send import target_for_phone
from .exotel_provider import e164
from .media_streams import request_auth

router=APIRouter(prefix='/api/lead-management/webhooks',tags=['Lead Management provider webhooks'])
_hits=OrderedDict();_lock=Lock()
RANK={'queued':0,'sent':1,'failed':2,'delivered':3,'read':4}
OUT={'stop','stop all','stopall','unsubscribe','cancel','end','quit'}
IN={'start','yes','unstop','resubscribe'}


def reserve(key):
    now=monotonic()
    with _lock:
        for old in list(_hits):
            if now-_hits[old][-1]>=60:del _hits[old]
        hits=[t for t in _hits.get(key,[]) if now-t<60]
        if len(hits)>=120 or (key not in _hits and len(_hits)>=10000):raise HTTPException(429,'Webhook rate limit exceeded')
        _hits[key]=hits+[now]


def signature_valid(signature,url,form,secret):
    if not secret or not url or not re.fullmatch(r'[A-Za-z0-9+/]{27}=',signature):return False
    canonical=url+''.join(key+form[key] for key in sorted(form))
    expected=base64.b64encode(hmac.new(secret.encode(),canonical.encode(),hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected,signature)


def status_update(session,tenant,form,sid):
    status=form['MessageStatus'].lower()
    if status in ('undelivered','canceled'):status='failed'
    if status not in RANK:return
    params=dict(tenant=tenant,sid=sid,status=status,code=form.get('ErrorCode') or None,error=form.get('ErrorMessage') or None)
    row=session.execute(text("SELECT id,status FROM tw_message WHERE tenant_id=:tenant AND provider_message_id=:sid AND direction='outbound' FOR UPDATE"),params).mappings().first()
    if not row or RANK.get(row['status'],-1)>RANK[status]:return
    params['id']=row['id']
    session.execute(text('''UPDATE tw_message SET status=:status,error_code=COALESCE(:code,error_code),error_message=COALESCE(:error,error_message),
        delivered_at=CASE WHEN :status IN ('delivered','read') THEN COALESCE(delivered_at,now()) ELSE delivered_at END WHERE tenant_id=:tenant AND id=:id'''),params)
    if status in ('delivered','read','failed'):
        session.execute(text('''UPDATE campaign_recipient SET status=:status,error_code=COALESCE(:code,error_code),error_message=COALESCE(:error,error_message),
            delivered_at=CASE WHEN :status IN ('delivered','read') THEN COALESCE(delivered_at,now()) ELSE delivered_at END
            WHERE tenant_id=:tenant AND tw_message_id=:id AND status IN ('sent','delivered','failed')'''),params)


def process(form):
    cfg=get_settings();sid=form.get('MessageSid') or form.get('SmsSid') or ''
    if not re.fullmatch(r'(?:SM|MM)[0-9a-fA-F]{32}',sid):return
    if form.get('AccountSid') and form['AccountSid']!=cfg.twilio_account_sid.strip():raise HTTPException(403,'Webhook account mismatch')
    tenant=default_tenant()
    if form.get('MessageStatus'):
        with tenant_session(tenant) as session:status_update(session,tenant,form,sid)
        return
    if 'Body' not in form:return
    source=form.get('From','');channel='whatsapp' if source.startswith('whatsapp:') else 'sms'
    sender=e164(source);recipient=e164(form.get('To',''))
    if not sender or not recipient:return
    expected=e164(cfg.twilio_whatsapp_from if channel=='whatsapp' else cfg.twilio_sms_from)
    if recipient!=expected:raise HTTPException(403,'Webhook recipient mismatch')
    body=form['Body']
    if len(body)>200000:raise HTTPException(413,'Message too large')
    try:count=max(0,min(10,int(form.get('NumMedia','0'))))
    except ValueError:raise HTTPException(400,'Invalid media count') from None
    attachments=[]
    for ordinal in range(count):
        url=form.get('MediaUrl'+str(ordinal))
        if url:
            request_auth(url,'twilio_inbound')
            attachments.append((url,form.get('MediaContentType'+str(ordinal),'application/octet-stream')[:200]))
    with tenant_session(tenant) as session:
        user=SimpleNamespace(tenant_id=tenant,user_id=None)
        target=target_for_phone(session,user,sender)
        params=dict(tenant=tenant,party=target['party_id'],channel=channel,sid=sid,body=body,sender=sender,recipient=recipient)
        session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),params)
        conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,:channel,:unlinked)
            ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET updated_at=now() RETURNING id'''),dict(params,unlinked=target['work_item_id'] is None))
        params['conv']=conv
        message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,from_number,to_number,body,provider_message_id,status,raw_payload)
            VALUES (:tenant,:conv,'inbound',:channel,:sender,:recipient,:body,:sid,'received',CAST(:raw AS jsonb))
            ON CONFLICT(provider_message_id) WHERE provider_message_id IS NOT NULL DO NOTHING RETURNING id'''),dict(params,raw=json.dumps(form)))
        if not message:return
        # STOP/START control messages update consent without creating a sales lead.
        if re.sub(r'[.!?,]+$','',body.strip().lower()) not in OUT | IN:
            from ..lead_capture import ensure_lead
            captured=ensure_lead(session,tenant,target['party_id'],'WhatsApp' if channel=='whatsapp' else 'Phone',body)
            target['work_item_id']=captured['id']
            session.execute(text('UPDATE tw_conversation SET is_unlinked=false WHERE tenant_id=:tenant AND id=:conv'),params)
        session.execute(text('''UPDATE tw_conversation SET last_message_text=:body,last_message_at=now(),last_inbound_at=now(),unread_count=unread_count+1,updated_at=now()
            WHERE tenant_id=:tenant AND id=:conv'''),params)
        extensions={'image/jpeg':'jpg','image/png':'png','image/gif':'gif','image/webp':'webp','video/mp4':'mp4','video/3gpp':'3gp','audio/mpeg':'mp3','audio/mp4':'m4a','audio/amr':'amr','audio/ogg':'ogg','application/pdf':'pdf','application/zip':'zip','text/plain':'txt'}
        for ordinal,(url,mime) in enumerate(attachments):
            ext=extensions.get(mime.lower(),'')
            asset=session.scalar(text('''INSERT INTO media_asset(tenant_id,filename,content_type,size_bytes,blob_url,is_library,source,provider_hosted)
                VALUES (:tenant,:name,:mime,0,:url,false,'twilio_inbound',true) RETURNING id'''),dict(params,name=f'whatsapp-{ordinal+1}'+('.'+ext if ext else ''),mime=mime,url=url))
            session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:message,:asset,:ordinal)'),dict(message=message,asset=asset,ordinal=ordinal))
        sentinel=session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'),params)
        if target['work_item_id']:
            if not sentinel:raise HTTPException(503,'System actor is not configured')
            session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,channel,verb,detail,tag,payload)
                VALUES (:tenant,:work,:party,'system',:actor,:name,:channel,:verb,:detail,'auto',CAST(:payload AS jsonb))'''),
                dict(params,work=target['work_item_id'],actor=sentinel,name=form.get('ProfileName') or 'Contact',verb='WhatsApp' if channel=='whatsapp' else 'SMS',
                    detail='Received: '+body,payload=json.dumps(dict(kind='twilio_message',channel=channel,direction='inbound',mediaCount=len(attachments),mediaMimes=[m for _,m in attachments]))))
        keyword=re.sub(r'[.!?,]+$','',body.strip().lower())
        opt_out=keyword in OUT;opt_in=keyword in IN and channel=='sms'
        if opt_out or opt_in:
            # Commit the opt-out with the message, so a retry can safely recover
            # either both records or neither. Do not acknowledge a lost opt-out.
            session.execute(text('UPDATE party_consent SET valid_to=CURRENT_DATE,updated_at=now() WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel AND valid_to IS NULL'),params)
            session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,:channel,:opt,:source)'''),
                dict(params,opt=not opt_out,source='inbound_stop_keyword' if opt_out else 'inbound_start_keyword'))


@router.post('/twilio')
async def webhook(request:Request):
    reserve(request.client.host if request.client else 'unknown')
    cfg=get_settings()
    if not cfg.twilio_auth_token.strip() or not cfg.twilio_webhook_url.strip():raise HTTPException(503,'Twilio webhook is not configured')
    if request.headers.get('content-type','').split(';')[0].lower()!='application/x-www-form-urlencoded':raise HTTPException(415,'Expected a form webhook')
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>1024*1024:raise HTTPException(413,'Webhook too large')
        chunks.append(chunk)
    try:
        pairs=parse_qsl(b''.join(chunks).decode('utf-8'),keep_blank_values=True,max_num_fields=200,errors='strict')
        form=dict(pairs)
        if len(form)!=len(pairs):raise ValueError()
    except (ValueError,UnicodeError):raise HTTPException(400,'Invalid webhook form') from None
    if not signature_valid(request.headers.get('x-twilio-signature',''),cfg.twilio_webhook_url.strip(),form,cfg.twilio_auth_token.strip()):raise HTTPException(403,'Invalid webhook signature')
    await run_in_threadpool(process,form)
    return Response(content='',media_type='text/plain')
