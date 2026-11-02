"""Gmail token refresh and attachment retrieval on fixed Google origins."""
import base64
import re
from datetime import datetime,timedelta,timezone
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import tenant_session


def account_token(tenant,account_id,user_id=None):
    params=dict(tenant=tenant,id=account_id,user=user_id)
    scope=" AND (app_user_id=CAST(:user AS uuid) OR is_shared=true)" if user_id else ''
    with tenant_session(tenant) as session:
        row=session.execute(text('SELECT id,refresh_token,access_token,expires_at FROM gmail_account WHERE tenant_id=:tenant AND id=:id AND revoked_at IS NULL'+scope),params).mappings().first()
        if not row:raise HTTPException(404,'Mailbox unavailable')
        if row['access_token'] and row['expires_at'] and row['expires_at']>datetime.now(timezone.utc)+timedelta(seconds=60):return row['access_token']
        refresh=row['refresh_token']
    cfg=get_settings()
    if not cfg.google_client_id.strip() or not cfg.google_client_secret.strip():raise HTTPException(503,'Gmail is not configured')
    try:
        response=httpx.post('https://oauth2.googleapis.com/token',data=dict(client_id=cfg.google_client_id,client_secret=cfg.google_client_secret,
            grant_type='refresh_token',refresh_token=refresh),timeout=10,follow_redirects=False)
        payload=response.json()
        if response.status_code==400 and payload.get('error')=='invalid_grant':raise MailboxRevoked()
        if not response.is_success or not isinstance(payload.get('access_token'),str) or not payload['access_token']:raise ValueError()
        expires=int(payload.get('expires_in',3600))
        if not 0<expires<=86400:raise ValueError()
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):raise HTTPException(502,'Mailbox access could not be refreshed; reconnect if needed') from None
    with tenant_session(tenant) as session:
        changed=session.execute(text('''UPDATE gmail_account SET access_token=:access,expires_at=:expires,updated_at=now()
            WHERE tenant_id=:tenant AND id=:id AND refresh_token=:refresh AND revoked_at IS NULL'''+scope+' RETURNING id'),
            dict(params,refresh=refresh,access=payload['access_token'],expires=datetime.now(timezone.utc)+timedelta(seconds=expires))).first()
        if not changed:raise HTTPException(409,'Mailbox connection changed; try again')
    return payload['access_token']


class MailboxRevoked(HTTPException):
    def __init__(self):super().__init__(401,'Reconnect this Gmail account')


def attachment(tenant,locator,user_id=None):
    match=re.fullmatch(r'gmail://([^/]+)/([^/]+)/([^/]+)',locator)
    if not match:raise HTTPException(502,'Invalid attachment reference')
    try:account_id=UUID(match[1])
    except ValueError:raise HTTPException(502,'Invalid attachment reference') from None
    token=account_token(tenant,account_id,user_id)
    url='https://gmail.googleapis.com/gmail/v1/users/me/messages/'+quote(match[2],safe='')+'/attachments/'+quote(match[3],safe='')
    try:
        with httpx.stream('GET',url,headers={'Authorization':'Bearer '+token},timeout=30,follow_redirects=False) as response:
            response.raise_for_status()
            chunks=[];size=0
            for chunk in response.iter_bytes(65536):
                size+=len(chunk)
                if size>36*1024*1024:raise ValueError()
                chunks.append(chunk)
        import json
        payload=json.loads(b''.join(chunks))
        raw=payload['data']
        if not isinstance(raw,str) or not re.fullmatch(r'[A-Za-z0-9_=-]*',raw):raise ValueError()
        data=base64.urlsafe_b64decode(raw+'='*(-len(raw)%4))
        if len(data)>25*1024*1024 or payload.get('size',len(data))!=len(data):raise ValueError()
        return data
    except (httpx.HTTPError,ValueError,TypeError,KeyError):raise HTTPException(502,'Could not retrieve the Gmail attachment') from None
