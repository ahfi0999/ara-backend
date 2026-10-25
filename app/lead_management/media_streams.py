"""Authenticated and short-lived signed attachment delivery."""
import hashlib
import hmac
import re
import time
from typing import Annotated
from urllib.parse import quote,urljoin,urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter,HTTPException,Query
from fastapi.responses import Response,StreamingResponse
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import tenant_session,default_tenant
from .identity import LeadAdmin
from .inbox_reads import parameters
from .media_library import ASSET_VISIBLE
from . import blob_provider,gmail_provider

router=APIRouter(prefix='/api/lead-management/media',tags=['Lead Management media'])


def signature_valid(asset_id,expires,signature,tenant=None):
    secret=get_settings().twilio_auth_token.strip()
    now=int(time.time()*1000)
    if not secret or expires<now or expires>now+900000 or not re.fullmatch(r'[0-9a-f]{64}',signature):return False
    payload=f'{asset_id}|{tenant}|{expires}' if tenant else f'{asset_id}|{expires}'
    return hmac.compare_digest(hmac.new(secret.encode(),payload.encode(),hashlib.sha256).hexdigest(),signature)


def content_headers(meta,download):
    filename=quote(meta['filename'],safe='')
    content_type=meta['content_type'].split(';')[0].lower().strip()
    if content_type not in blob_provider.ALLOWED_TYPES:content_type='application/octet-stream'
    return {'Content-Type':content_type,'Content-Disposition':('attachment' if download else 'inline')+"; filename*=UTF-8''"+filename,
        'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer'}


def request_auth(url,source,redirect=False):
    cfg=get_settings()
    try:
        parsed=urlsplit(url);host=parsed.hostname or ''
        if parsed.scheme!='https' or parsed.username or parsed.password or parsed.port not in (None,443):raise ValueError()
    except ValueError:raise HTTPException(502,'Invalid media origin') from None
    if source=='user_upload':
        blob_provider.validate_url(url)
        return ('bearer',blob_provider.credentials()[0]) if '.private.blob.' in host else None
    if source=='twilio_inbound':
        if host=='api.twilio.com' and parsed.path.startswith('/2010-04-01/Accounts/'+cfg.twilio_account_sid.strip()+'/Messages/'):
            if not cfg.twilio_account_sid or not cfg.twilio_auth_token:raise HTTPException(503,'Twilio media is not configured')
            return (cfg.twilio_account_sid,cfg.twilio_auth_token)
        if redirect and (host=='media.twiliocdn.com' or host.endswith('.twiliocdn.com') or re.fullmatch(r'(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com',host)):return None
    if source=='exotel_recording':
        if re.fullmatch(r's3[.-][a-z0-9-]+\.amazonaws\.com',host) and parsed.path.startswith('/exotelrecordings/'):return None
        if host=='recordings.exotel.com':
            if not cfg.exotel_api_key or not cfg.exotel_api_token:raise HTTPException(503,'Call recordings are not configured')
            return (cfg.exotel_api_key,cfg.exotel_api_token)
        if host=='exotelrecordings.s3.amazonaws.com' or (redirect and re.fullmatch(r'(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com',host)):return None
    raise HTTPException(502,'Unsupported media origin')


def stream_file(meta,tenant,user_id=None,download=False):
    headers=content_headers(meta,download)
    if meta['source']=='gmail_attachment':
        return Response(content=gmail_provider.attachment(tenant,meta['blob_url'],user_id),headers=headers)
    client=httpx.Client(timeout=30,follow_redirects=False)
    response=None
    try:
        url=meta['blob_url']
        for attempt in range(4):
            auth=request_auth(url,meta['source'],redirect=attempt>0)
            outgoing={}
            if auth and auth[0]=='bearer':outgoing['Authorization']='Bearer '+auth[1];auth=None
            request=client.build_request('GET',url,headers=outgoing)
            response=client.send(request,auth=auth,stream=True)
            if response.is_redirect:
                next_url=urljoin(url,response.headers.get('location',''));response.close()
                if not next_url or next_url==url:raise HTTPException(502,'Invalid media redirect')
                url=next_url;continue
            response.raise_for_status()
            try:length=int(response.headers.get('content-length','0'))
            except ValueError:raise HTTPException(502,'Invalid media length') from None
            if length>blob_provider.MAX_BYTES:raise HTTPException(413,'Media exceeds storage size limit')
            break
        else:raise HTTPException(502,'Too many media redirects')
    except Exception as error:
        if response is not None:response.close()
        client.close()
        if isinstance(error,HTTPException):raise
        raise HTTPException(502,'Could not retrieve this media file') from None
    def chunks():
        try:
            size=0
            for chunk in response.iter_bytes(65536):
                size+=len(chunk)
                if size>blob_provider.MAX_BYTES:raise RuntimeError('Media size limit exceeded')
                yield chunk
        finally:response.close();client.close()
    return StreamingResponse(chunks(),headers=headers)


@router.get('/proxy/{asset_id}')
def proxy(asset_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        meta=session.execute(text(f'''SELECT a.filename,a.content_type,a.blob_url,a.source FROM media_asset a
            WHERE a.tenant_id=:tenant AND a.id=:id AND {ASSET_VISIBLE}'''),parameters(user,id=asset_id)).mappings().first()
        if not meta:raise HTTPException(404,'Asset not found')
        meta=dict(meta)
    return stream_file(meta,user.tenant_id,user.user_id)


@router.get('/fetch/{asset_id}')
def signed_fetch(asset_id:UUID,exp:int=0,sig:Annotated[str,Query(max_length=128)]='',tenant:UUID|None=None):
    if not signature_valid(asset_id,exp,sig,tenant):raise HTTPException(403,'Invalid or expired media link')
    resolved=str(tenant) if tenant else default_tenant()
    with tenant_session(resolved) as session:
        meta=session.execute(text('''SELECT a.filename,a.content_type,a.blob_url,a.source FROM media_asset a
            WHERE a.tenant_id=:tenant AND a.id=:id AND (a.deleted_at IS NULL OR EXISTS(
                SELECT 1 FROM tw_message_media mm JOIN tw_message m ON m.id=mm.message_id AND m.tenant_id=:tenant WHERE mm.asset_id=a.id))'''),dict(tenant=resolved,id=asset_id)).mappings().first()
        if not meta:raise HTTPException(404,'Asset not found')
        meta=dict(meta)
    return stream_file(meta,resolved,download=True)
