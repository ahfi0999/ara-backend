"""Account connections bound to the existing Beta identity, with expiring state.

The Next.js browser boundary also binds state to an HttpOnly cookie. Provider
codes are exchanged once, server-side. Tokens retain the existing database format
for compatibility with the remaining inbox workers.
"""
from datetime import datetime,timedelta,timezone
import secrets
from typing import Annotated,Literal
from urllib.parse import urlsplit,urlunsplit,urlencode,parse_qsl
import httpx
import jwt
from fastapi import APIRouter,HTTPException,Query
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from ..config import get_settings
from .database import tenant_session
from .identity import LeadAdmin

router=APIRouter(prefix='/api/lead-management/auth',tags=['Lead Management account connections'])
Provider=Literal['slack','google']
GOOGLE_SCOPES='https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/gmail.send openid email'


def config(provider):
    settings=get_settings()
    result={key:getattr(settings,f'{provider}_{key}').strip() for key in ('client_id','client_secret','redirect_uri','state_secret')}
    if not all(result.values()):raise HTTPException(503,f'{provider.title()} connection is not configured')
    base=urlsplit(settings.lead_management_web_app_url);redirect=urlsplit(result['redirect_uri'])
    if redirect.scheme not in ('http','https') or (redirect.scheme,redirect.netloc)!=(base.scheme,base.netloc) or redirect.path!=f'/admin/lead-management/api/auth/{provider}/callback':
        raise HTTPException(503,f'{provider.title()} callback must use the Beta account-connection URL')
    return result


def safe_return(value):
    base=get_settings().lead_management_web_app_url.rstrip('/')
    target=urlsplit(value);allowed=urlsplit(base)
    if (target.scheme,target.netloc)==(allowed.scheme,allowed.netloc) and (target.path==allowed.path or target.path.startswith(allowed.path+'/')) and not target.username and not target.password and '\\' not in value:
        return value
    return base


def state_for(provider,user,return_to,shared):
    now=datetime.now(timezone.utc)
    return jwt.encode(dict(sub=str(user.user_id),tenant=str(user.tenant_id),aud='fiona-connect-'+provider,
        iat=now,exp=now+timedelta(minutes=10),jti=secrets.token_urlsafe(24),returnTo=safe_return(return_to),shared=shared),config(provider)['state_secret'],algorithm='HS256')


def verify_state(provider,user,state):
    try:
        data=jwt.decode(state,config(provider)['state_secret'],algorithms=['HS256'],audience='fiona-connect-'+provider,
            options={'require':['sub','tenant','aud','iat','exp','jti','returnTo','shared']})
        if data['sub']!=str(user.user_id) or data['tenant']!=str(user.tenant_id) or data['exp']-data['iat']>600:raise ValueError()
        return data
    except (jwt.PyJWTError,ValueError,TypeError):raise HTTPException(400,'Connection expired or belongs to another session. Start again.') from None


def provider_json(url,*,form=None,token=None):
    try:
        with httpx.Client(timeout=10,follow_redirects=False) as client:
            result=client.post(url,data=form) if form is not None else client.get(url,headers={'Authorization':'Bearer '+token})
        if not result.is_success:raise HTTPException(502,'Account provider rejected the connection')
        data=result.json()
        if not isinstance(data,dict):raise ValueError()
        return data
    except (httpx.HTTPError,ValueError):raise HTTPException(502,'Account provider is temporarily unavailable') from None


@router.get('/{provider}/authorize-url')
def authorize(provider:Provider,user:LeadAdmin,returnTo:Annotated[str,Query(max_length=2000)]='',shared:str='1'):
    cfg=config(provider);state=state_for(provider,user,returnTo,shared!='0')
    params=dict(client_id=cfg['client_id'],redirect_uri=cfg['redirect_uri'],state=state)
    if provider=='slack':
        base='https://slack.com/oauth/v2/authorize';params['user_scope']='channels:read,groups:read,chat:write,im:write'
    else:
        base='https://accounts.google.com/o/oauth2/v2/auth'
        params.update(response_type='code',scope=GOOGLE_SCOPES,access_type='offline',prompt='consent')
        if get_settings().gmail_internal_domain.strip():params['hd']=get_settings().gmail_internal_domain.strip().lower()
    return dict(url=base+'?'+urlencode(params))


class CallbackBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    code:str=Field(min_length=1,max_length=8192)
    state:str=Field(min_length=1,max_length=8192)


@router.post('/{provider}/callback')
def callback(provider:Provider,body:CallbackBody,user:LeadAdmin):
    state=verify_state(provider,user,body.state);cfg=config(provider)
    form=dict(client_id=cfg['client_id'],client_secret=cfg['client_secret'],redirect_uri=cfg['redirect_uri'],code=body.code)
    if provider=='slack':
        data=provider_json('https://slack.com/api/oauth.v2.access',form=form)
        account=data.get('authed_user') or {}
        if not data.get('ok') or not account.get('access_token') or not account.get('id'):raise HTTPException(502,'Slack did not return an authorized user token')
        with tenant_session(user.tenant_id) as session:
            session.execute(text('''INSERT INTO slack_user_link(tenant_id,app_user_id,slack_user_id,slack_team_id,user_token,scopes,connected_at,revoked_at)
                VALUES (:tenant,:user,:slack_user,:team,:token,:scopes,now(),NULL)
                ON CONFLICT(app_user_id) DO UPDATE SET slack_user_id=EXCLUDED.slack_user_id,slack_team_id=EXCLUDED.slack_team_id,
                user_token=EXCLUDED.user_token,scopes=EXCLUDED.scopes,connected_at=now(),revoked_at=NULL,updated_at=now()
                WHERE slack_user_link.tenant_id=EXCLUDED.tenant_id'''),dict(tenant=user.tenant_id,user=user.user_id,
                slack_user=account['id'],team=(data.get('team') or {}).get('id'),token=account['access_token'],scopes=account.get('scope')))
    else:
        form['grant_type']='authorization_code';data=provider_json('https://oauth2.googleapis.com/token',form=form)
        if not data.get('refresh_token') or not data.get('access_token'):raise HTTPException(502,'Google did not return offline mailbox access. Reconnect with consent.')
        profile=provider_json('https://gmail.googleapis.com/gmail/v1/users/me/profile',token=data['access_token'])
        email=str(profile.get('emailAddress') or '').strip().lower();settings=get_settings()
        domain=settings.gmail_internal_domain.strip().lower()
        if not email or '@' not in email:raise HTTPException(502,'Google did not return a mailbox identity')
        if domain and email.rsplit('@',1)[1]!=domain:raise HTTPException(403,'Connect your permitted work Google account')
        shared=state['shared'] is True or email==settings.gmail_shared_account_email.strip().lower()
        try:expires=datetime.now(timezone.utc)+timedelta(seconds=max(1,min(int(data.get('expires_in',3600)),86400)))
        except (ValueError,TypeError):raise HTTPException(502,'Google returned an invalid token expiry') from None
        with tenant_session(user.tenant_id) as session:
            # Serialize connects/disconnects for this user and mailbox cache.
            session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:tenant),7092)'),dict(tenant=user.tenant_id))
            session.execute(text('''UPDATE gmail_account SET app_user_id=NULL,revoked_at=now(),updated_at=now()
                WHERE tenant_id=:tenant AND app_user_id=:user AND lower(email)<>:email'''),dict(tenant=user.tenant_id,user=user.user_id,email=email))
            session.execute(text('''INSERT INTO gmail_account(tenant_id,app_user_id,email,refresh_token,access_token,expires_at,scopes,is_shared,connected_at,revoked_at,sync_error_count,sync_error)
                VALUES (:tenant,:user,:email,:refresh,:access,:expires,:scopes,:shared,now(),NULL,0,NULL)
                ON CONFLICT(tenant_id,lower(email)) DO UPDATE SET app_user_id=EXCLUDED.app_user_id,refresh_token=EXCLUDED.refresh_token,
                access_token=EXCLUDED.access_token,expires_at=EXCLUDED.expires_at,scopes=EXCLUDED.scopes,is_shared=EXCLUDED.is_shared,
                connected_at=now(),revoked_at=NULL,sync_error_count=0,sync_error=NULL,updated_at=now()'''),dict(tenant=user.tenant_id,user=user.user_id,email=email,
                refresh=data['refresh_token'],access=data['access_token'],expires=expires,scopes=data.get('scope',''),shared=shared))
    target=urlsplit(safe_return(state['returnTo']));query=dict(parse_qsl(target.query));query['slackConnected' if provider=='slack' else 'gmailConnected']='1'
    return dict(redirectUrl=urlunsplit((target.scheme,target.netloc,target.path,urlencode(query),target.fragment)))


@router.get('/google/status')
def google_status(user:LeadAdmin):
    configured=True
    try:config('google')
    except HTTPException:configured=False
    with tenant_session(user.tenant_id) as session:
        mine=session.execute(text('''SELECT email,connected_at AS "connectedAt",revoked_at AS "revokedAt",last_synced_at AS "lastSyncedAt",
            sync_error AS "syncError",is_shared AS "isShared" FROM gmail_account WHERE tenant_id=:tenant AND app_user_id=:user AND revoked_at IS NULL LIMIT 1'''),dict(tenant=user.tenant_id,user=user.user_id)).mappings().first()
        shared=session.scalar(text('SELECT email FROM gmail_account WHERE tenant_id=:tenant AND is_shared=true AND revoked_at IS NULL ORDER BY connected_at DESC LIMIT 1'),dict(tenant=user.tenant_id))
        return dict(connected=mine is not None,account=dict(mine) if mine else None,shared=shared,configured=configured,sharedEmailConfigured=get_settings().gmail_shared_account_email.strip().lower() or None)


@router.post('/{provider}/disconnect')
def disconnect(provider:Provider,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        if provider=='google':
            session.execute(text('SELECT pg_advisory_xact_lock(hashtext(:tenant),7092)'),dict(tenant=user.tenant_id))
            session.execute(text('UPDATE gmail_account SET revoked_at=now(),app_user_id=NULL,updated_at=now() WHERE tenant_id=:tenant AND app_user_id=:user'),dict(tenant=user.tenant_id,user=user.user_id))
        else:session.execute(text('DELETE FROM slack_user_link WHERE tenant_id=:tenant AND app_user_id=:user'),dict(tenant=user.tenant_id,user=user.user_id))
    return dict(ok=True)
