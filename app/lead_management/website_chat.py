"""Visitor chat access via the website's private key and hashed session token."""
import hashlib
import hmac
import json
import re
import secrets
from collections import OrderedDict
from datetime import datetime,timedelta,timezone
from threading import Lock
from time import monotonic

from fastapi import APIRouter,HTTPException,Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import tenant_session,default_tenant

router=APIRouter(prefix='/api/lead-management/website-chat',tags=['Lead Management website chat'])
_hits=OrderedDict();_lock=Lock()


def authorized(request):
    expected=get_settings().intake_api_key.strip();supplied=request.headers.get('x-intake-key','').strip()
    return bool(expected and supplied and hmac.compare_digest(expected.encode(),supplied.encode()))


def allow(key,limit):
    now=monotonic()
    with _lock:
        for old in list(_hits):
            if now-_hits[old][-1]>=60:del _hits[old]
        recent=[t for t in _hits.get(key,[]) if now-t<60]
        if len(recent)>=limit or (key not in _hits and len(_hits)>=10000):return False
        _hits[key]=recent+[now]
    return True


async def json_body(request,limit=1024*1024):
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>limit:raise HTTPException(413,'Request too large')
        chunks.append(chunk)
    try:
        value=json.loads(b''.join(chunks) or b'{}')
        if not isinstance(value,dict):raise ValueError()
        return value
    except (ValueError,UnicodeError):raise HTTPException(400,'Invalid request body') from None


def create_session(session,tenant,party,advisor,visitor=None,recommendation=None):
    token=secrets.token_urlsafe(32);expires=datetime.now(timezone.utc)+timedelta(days=7)
    visitor=(visitor or '').strip()[:2000] or 'Requested a human advisor from the website AI chat.'
    params=dict(tenant=tenant,party=party,advisor=advisor,body=visitor)
    conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,assigned_user_id,status,is_unlinked,last_message_text,last_message_at,last_inbound_at,unread_count)
        VALUES (:tenant,:party,'web',:advisor,'open',false,:body,now(),now(),1)
        ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET assigned_user_id=COALESCE(tw_conversation.assigned_user_id,EXCLUDED.assigned_user_id),
        status='open',last_message_text=EXCLUDED.last_message_text,last_message_at=now(),last_inbound_at=now(),unread_count=tw_conversation.unread_count+1,updated_at=now() RETURNING id'''),params)
    params['conv']=conv
    session.execute(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,status,raw_payload)
        VALUES (:tenant,:conv,'inbound','web','message','website:visitor','website:advisor',:body,'received',jsonb_build_object('origin','website_ai_handoff'))'''),params)
    if recommendation and recommendation.strip():
        session.execute(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,status,raw_payload)
            VALUES (:tenant,:conv,'outbound','web','message','website:ai','website:visitor',:body,'sent',jsonb_build_object('origin','website_ai_context','visibleToVisitor',false))'''),dict(params,body=recommendation.strip()[:2000]))
    session.execute(text('''INSERT INTO web_chat_session(tenant_id,conversation_id,token_hash,expires_at) VALUES (:tenant,:conv,:hash,:expires)
        ON CONFLICT(conversation_id) DO UPDATE SET token_hash=EXCLUDED.token_hash,expires_at=EXCLUDED.expires_at,last_seen_at=now(),closed_at=NULL,updated_at=now()'''),
        dict(params,hash=hashlib.sha256(token.encode()).hexdigest(),expires=expires))
    return dict(conversationId=str(conv),token=token,expiresAt=expires.isoformat())


def access(session,tenant,token):
    if not re.fullmatch(r'[A-Za-z0-9_-]{40,60}',token):raise HTTPException(401,'Chat session expired')
    row=session.execute(text('''SELECT s.id,s.conversation_id FROM web_chat_session s JOIN tw_conversation c ON c.id=s.conversation_id AND c.tenant_id=s.tenant_id
        WHERE s.tenant_id=:tenant AND s.token_hash=:hash AND s.closed_at IS NULL AND s.expires_at>now() AND c.channel='web' FOR UPDATE OF s'''),
        dict(tenant=tenant,hash=hashlib.sha256(token.encode()).hexdigest())).mappings().first()
    if not row:raise HTTPException(401,'Chat session expired')
    session.execute(text('UPDATE web_chat_session SET last_seen_at=now() WHERE tenant_id=:tenant AND id=:id'),dict(tenant=tenant,id=row['id']))
    return row['conversation_id']


def poll_data(token):
    tenant=default_tenant()
    with tenant_session(tenant) as session:
        conv=access(session,tenant,token)
        rows=session.execute(text('''SELECT id,direction,body,sent_at AS "sentAt" FROM tw_message WHERE tenant_id=:tenant AND conversation_id=:conv
            AND channel='web' AND kind='message' AND body IS NOT NULL AND NOT(COALESCE(raw_payload,'{}'::jsonb) @> jsonb_build_object('visibleToVisitor',false))
            ORDER BY sent_at ASC,id ASC LIMIT 200'''),dict(tenant=tenant,conv=conv)).mappings().all()
        return dict(ok=True,status='human',messages=[dict(row) for row in rows])


def send_data(token,body):
    tenant=default_tenant()
    with tenant_session(tenant) as session:
        conv=access(session,tenant,token)
        params=dict(tenant=tenant,conv=conv,body=body)
        row=session.execute(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,status,raw_payload)
            VALUES (:tenant,:conv,'inbound','web','message','website:visitor','website:advisor',:body,'received',jsonb_build_object('origin','website_human_chat'))
            RETURNING id,sent_at AS "sentAt"'''),params).mappings().one()
        session.execute(text('''UPDATE tw_conversation SET last_message_text=:body,last_message_at=now(),last_inbound_at=now(),unread_count=unread_count+1,status='open',updated_at=now()
            WHERE tenant_id=:tenant AND id=:conv'''),params)
        return dict(ok=True,message=dict(row))


@router.post('/poll')
async def poll(request:Request):
    if not authorized(request):return JSONResponse(status_code=404,content=dict(ok=False))
    return await run_in_threadpool(poll_data,request.headers.get('x-chat-token','').strip())


@router.post('/send',status_code=201)
async def send(request:Request):
    if not authorized(request):return JSONResponse(status_code=404,content=dict(ok=False))
    token=request.headers.get('x-chat-token','').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{40,60}',token):raise HTTPException(401,'Chat session expired')
    if not allow('chat:'+hashlib.sha256(token.encode()).hexdigest(),20):raise HTTPException(429,'Please wait before sending another message')
    data=await json_body(request,10000);body=data.get('body','')
    if not isinstance(body,str) or not body.strip():raise HTTPException(400,'Message is required')
    return await run_in_threadpool(send_data,token,body.strip()[:2000])
