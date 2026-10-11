"""Slack workspace and per-user directory; credentials remain server-side."""
from typing import Literal
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .slack_api import call_api,all_items

router=APIRouter(prefix='/api/lead-management',tags=['Lead Management Slack workspace'])
Kind=Literal['channel','user']
CHANNELS='''SELECT slack_id AS id,name,is_private AS "isPrivate",is_member AS "isMember",topic FROM slack_channel_cache WHERE tenant_id=:tenant AND is_archived=false ORDER BY is_member DESC,name'''
USERS='''SELECT slack_id AS id,name,COALESCE(display_name,real_name,name) AS label,real_name AS "realName",email,image_url AS "imageUrl" FROM slack_user_cache WHERE tenant_id=:tenant AND is_deleted=false AND is_bot=false ORDER BY COALESCE(display_name,real_name,name)'''


def bot_token(tenant):
    with tenant_session(tenant) as session:
        return session.scalar(text('SELECT bot_token FROM slack_workspace WHERE tenant_id=:tenant LIMIT 1'),dict(tenant=tenant))


def user_token(user):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('''SELECT user_token AS token,slack_user_id AS "slackUserId",slack_team_id AS "slackTeamId"
            FROM slack_user_link WHERE tenant_id=:tenant AND app_user_id=:user AND revoked_at IS NULL LIMIT 1'''),dict(tenant=user.tenant_id,user=user.user_id)).mappings().first()
        return dict(row) if row else None


@router.get('/integrations/slack/workspace')
def workspace(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'workspace':session.execute(text('''SELECT id,team_id AS "teamId",team_name AS "teamName",bot_token IS NOT NULL AS "hasToken",installed_at AS "installedAt"
            FROM slack_workspace WHERE tenant_id=:tenant LIMIT 1'''),dict(tenant=user.tenant_id)).mappings().first()}


class WorkspaceBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    botToken:str=Field(pattern=r'^xoxb-',max_length=10000)


@router.post('/integrations/slack/workspace')
def save_workspace(body:WorkspaceBody,user:LeadAdmin):
    info=call_api('auth.test',body.botToken,body={})
    if not info.get('team_id'):raise HTTPException(502,'Slack did not return a workspace')
    with tenant_session(user.tenant_id) as session:
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,7302))'),dict(key=user.tenant_id+':slack'))
        old=session.scalar(text('SELECT team_id FROM slack_workspace WHERE tenant_id=:tenant FOR UPDATE'),dict(tenant=user.tenant_id))
        if old and old!=info['team_id']:
            for table in ('slack_channel_cache','slack_user_cache'):
                session.execute(text(f'DELETE FROM {table} WHERE tenant_id=:tenant'),dict(tenant=user.tenant_id))
        session.execute(text('''INSERT INTO slack_workspace(tenant_id,team_id,team_name,bot_token,installed_at)
            VALUES (:tenant,:team,:name,:token,now()) ON CONFLICT(tenant_id) DO UPDATE SET team_id=EXCLUDED.team_id,team_name=EXCLUDED.team_name,
            bot_token=EXCLUDED.bot_token,installed_at=now(),updated_at=now()'''),dict(tenant=user.tenant_id,team=info['team_id'],name=info.get('team'),token=body.botToken))
    return dict(ok=True,teamName=info.get('team'),teamId=info['team_id'],botUser=info.get('user'))


@router.post('/integrations/slack/workspace/test')
def test_workspace(user:LeadAdmin):
    token=bot_token(user.tenant_id)
    if not token:raise HTTPException(409,'No bot token configured')
    info=call_api('auth.test',token,body={})
    return dict(ok=True,teamName=info.get('team'),teamId=info.get('team_id'),botUser=info.get('user'),url=info.get('url'))


@router.post('/integrations/slack/directory/refresh')
def refresh(user:LeadAdmin):
    token=bot_token(user.tenant_id)
    if not token:raise HTTPException(409,'No bot token configured')
    channels=all_items(token,'channel');users=all_items(token,'user')
    with tenant_session(user.tenant_id) as session:
        current=session.scalar(text('SELECT bot_token FROM slack_workspace WHERE tenant_id=:tenant FOR UPDATE'),dict(tenant=user.tenant_id))
        if current!=token:raise HTTPException(409,'Workspace changed during refresh; refresh again')
        session.execute(text('UPDATE slack_channel_cache SET is_archived=true WHERE tenant_id=:tenant'),dict(tenant=user.tenant_id))
        session.execute(text('UPDATE slack_user_cache SET is_deleted=true WHERE tenant_id=:tenant'),dict(tenant=user.tenant_id))
        for channel in channels:
            session.execute(text('''INSERT INTO slack_channel_cache(tenant_id,slack_id,name,is_private,is_archived,is_member,topic,synced_at)
                VALUES (:tenant,:id,:name,:private,:archived,:member,:topic,now()) ON CONFLICT(tenant_id,slack_id) DO UPDATE SET
                name=EXCLUDED.name,is_private=EXCLUDED.is_private,is_archived=EXCLUDED.is_archived,is_member=EXCLUDED.is_member,topic=EXCLUDED.topic,synced_at=now(),updated_at=now()'''),
                dict(tenant=user.tenant_id,id=channel['id'],name=channel['name'],private=bool(channel.get('is_private')),archived=bool(channel.get('is_archived')),member=bool(channel.get('is_member')),topic=(channel.get('topic') or {}).get('value')))
        for person in users:
            profile=person.get('profile') or {}
            session.execute(text('''INSERT INTO slack_user_cache(tenant_id,slack_id,name,real_name,display_name,email,is_bot,is_deleted,image_url,synced_at)
                VALUES (:tenant,:id,:name,:real,:display,:email,:bot,:deleted,:image,now()) ON CONFLICT(tenant_id,slack_id) DO UPDATE SET
                name=EXCLUDED.name,real_name=EXCLUDED.real_name,display_name=EXCLUDED.display_name,email=EXCLUDED.email,is_bot=EXCLUDED.is_bot,is_deleted=EXCLUDED.is_deleted,image_url=EXCLUDED.image_url,synced_at=now(),updated_at=now()'''),
                dict(tenant=user.tenant_id,id=person['id'],name=person['name'],real=profile.get('real_name') or person.get('real_name'),display=profile.get('display_name'),email=profile.get('email'),bot=bool(person.get('is_bot')),deleted=bool(person.get('deleted')),image=profile.get('image_72') or profile.get('image_192')))
    return dict(ok=True,channelCount=len(channels),userCount=len(users))


def cached_directory(user,kind):
    with tenant_session(user.tenant_id) as session:
        return {'kind':kind,'items':session.execute(text(CHANNELS if kind=='channel' else USERS),dict(tenant=user.tenant_id)).mappings().all()}


@router.get('/integrations/slack/directory')
def directory(user:LeadAdmin,kind:Kind='channel'):
    return cached_directory(user,kind)


def link_status(user,include_scopes=False):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('''SELECT slack_user_id AS "slackUserId",slack_team_id AS "slackTeamId",connected_at AS "connectedAt"'''+(',scopes' if include_scopes else '')+'''
            FROM slack_user_link WHERE tenant_id=:tenant AND app_user_id=:user AND revoked_at IS NULL LIMIT 1'''),dict(tenant=user.tenant_id,user=user.user_id)).mappings().first()
        return {'connected':True,'link':dict(row)} if row else {'connected':False}


@router.get('/integrations/slack/my-status')
def my_status(user:LeadAdmin):return link_status(user,True)


@router.get('/share-slack/my-status')
def share_status(user:LeadAdmin):return link_status(user)


@router.get('/share-slack/workspace-status')
def workspace_status(user:LeadAdmin):return {'hasBotToken':bool(bot_token(user.tenant_id))}


def personal_directory(user,kind,allow_cache):
    if kind=='user':return cached_directory(user,kind)
    link=user_token(user)
    if not link:
        if allow_cache:return cached_directory(user,kind) if bot_token(user.tenant_id) else {'kind':kind,'items':[]}
        raise HTTPException(409,'Slack not connected. Click Connect Slack first.')
    channels=all_items(link['token'],'channel')
    return {'kind':kind,'items':[dict(id=row['id'],name=row['name'],isPrivate=bool(row.get('is_private')),isMember=True,topic=(row.get('topic') or {}).get('value'))
        for row in channels if row.get('is_member') and not row.get('is_archived')]}


@router.get('/integrations/slack/my-directory')
def my_directory(user:LeadAdmin,kind:Kind='channel'):return personal_directory(user,kind,False)


@router.get('/share-slack/directory')
def share_directory(user:LeadAdmin,kind:Kind='channel'):return personal_directory(user,kind,True)
