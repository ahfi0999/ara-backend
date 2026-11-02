"""Zoom account and class operations. All database work uses SQLAlchemy."""
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from typing import Annotated, Literal
from urllib.parse import urlencode, quote, urlparse
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .auth import Principal, require_permission
from .orm import unit_of_work
from .config import get_settings
from .zoom_security import encryption_key, seal
from .zoom_client import zoom_config, request_tokens, s2s_token, zoom_get_with_token, zoom_get, Reauthorize

router = APIRouter(prefix='/api/lms/zoom', tags=['Zoom'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]


def row(session, sql, params=None):
    return session.execute(text(sql), params or {}).mappings().first()


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Callback(StrictBody):
    code: str = Field(min_length=1, max_length=2000, repr=False)
    state: str = Field(pattern=r'^[a-f0-9]{64}$', repr=False)


@router.post('/connect')
def connect(principal: Admin):
    config = zoom_config()
    state = secrets.token_hex(32)
    with unit_of_work() as session:
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:id, 7091))'), {'id': principal.subject})
        session.execute(text('DELETE FROM "ZoomOAuthState" WHERE "expiresAt"<NOW() OR "adminId"=:id'), {'id': principal.subject})
        session.execute(text('INSERT INTO "ZoomOAuthState" (hash,"adminId","expiresAt") VALUES (:hash,:id,:expires)'),
            {'hash': hashlib.sha256(state.encode()).hexdigest(), 'id': principal.subject, 'expires': datetime.now(timezone.utc) + timedelta(minutes=10)})
    return {'state': state, 'url': 'https://zoom.us/oauth/authorize?' + urlencode({
        'response_type': 'code', 'client_id': config.zoom_client_id, 'redirect_uri': config.zoom_redirect_uri, 'state': state})}


@router.post('/callback')
def callback(body: Callback, principal: Admin):
    config = zoom_config()
    with unit_of_work() as session:
        consumed = session.execute(text('DELETE FROM "ZoomOAuthState" WHERE hash=:hash AND "adminId"=:id AND "expiresAt">NOW() RETURNING hash'),
            {'hash': hashlib.sha256(body.state.encode()).hexdigest(), 'id': principal.subject}).first()
    if not consumed:
        raise HTTPException(400, 'Invalid or expired Zoom authorization')
    try:
        tokens = request_tokens({'grant_type': 'authorization_code', 'code': body.code, 'redirect_uri': config.zoom_redirect_uri})
        scopes = set(tokens['scope'].split())
        if not scopes.intersection({'user:read:user:admin', 'user:read:admin', 'user:write:admin'}) or not scopes.intersection({'meeting:read:meeting:admin', 'meeting:read:admin', 'meeting:write:admin'}):
            raise HTTPException(400, 'Account-level user and meeting scopes are required')
        profile = zoom_get_with_token('/users/me', tokens['access_token'])
    except Reauthorize:
        raise HTTPException(400, 'Zoom authorization expired; connect again') from None
    if not isinstance(profile, dict) or not isinstance(profile.get('account_id'), str) or not profile['account_id'] or not isinstance(profile.get('email'), str) or '@' not in profile['email']:
        raise HTTPException(502, 'Invalid Zoom account response')
    with unit_of_work() as session:
        session.execute(text('''INSERT INTO "ZoomAccount" (id,"zoomAccountId",label,"connectedBy",credentials,"expiresAt",scopes,status,"authorizedAt","createdAt","updatedAt")
            VALUES (:id,:account,:label,:actor,:credentials,:expires,:scopes,'CONNECTED',NOW(),NOW(),NOW())
            ON CONFLICT ("zoomAccountId") DO UPDATE SET label=EXCLUDED.label,"connectedBy"=EXCLUDED."connectedBy",credentials=EXCLUDED.credentials,
            "expiresAt"=EXCLUDED."expiresAt",scopes=EXCLUDED.scopes,status='CONNECTED',"authorizedAt"=NOW(),"updatedAt"=NOW()'''),
            {'id': uuid4().hex, 'account': profile['account_id'], 'label': profile['email'], 'actor': principal.subject,
             'credentials': seal(tokens), 'expires': datetime.now(timezone.utc) + timedelta(seconds=tokens['expires_in']), 'scopes': tokens['scope']})
    return {'message': 'Zoom account connected'}


class ServerToServer(StrictBody):
    accountId: str = Field(min_length=5, max_length=100, pattern=r'^[A-Za-z0-9_\-]+$')
    clientId: str = Field(min_length=5, max_length=200, repr=False)
    clientSecret: str = Field(min_length=5, max_length=200, repr=False)
    label: str = Field(default='', max_length=120)


@router.post('/accounts/server-to-server', status_code=201)
def add_server_to_server(body: ServerToServer, principal: Admin):
    """Connect a Zoom account with its own Server-to-Server OAuth app keys.

    No browser sign-in or public callback is needed, so accounts can be swapped at any time:
    add the new account here and deactivate the old one. Keys are stored encrypted.
    """
    encryption_key()
    try:
        token, expires = s2s_token(body.accountId, body.clientId, body.clientSecret)
    except Reauthorize:
        raise HTTPException(400, 'Zoom rejected these keys. Check the Account ID, Client ID and Client Secret, and that the app is activated') from None
    label = body.label
    try:
        profile = zoom_get_with_token('/users/me', token)
        if isinstance(profile, dict) and isinstance(profile.get('email'), str) and not label:
            label = profile['email']
    except (Reauthorize, HTTPException):
        pass  # The user:read scope is optional; recordings only need cloud_recording scopes.
    credentials = {'type': 's2s', 'client_id': body.clientId, 'client_secret': body.clientSecret, 'access_token': token}
    with unit_of_work() as session:
        session.execute(text('''INSERT INTO "ZoomAccount" (id,"zoomAccountId",label,"connectedBy",credentials,"expiresAt",scopes,status,"authorizedAt","createdAt","updatedAt")
            VALUES (:id,:account,:label,:actor,:credentials,:expires,:scopes,'CONNECTED',NOW(),NOW(),NOW())
            ON CONFLICT ("zoomAccountId") DO UPDATE SET label=EXCLUDED.label,"connectedBy"=EXCLUDED."connectedBy",credentials=EXCLUDED.credentials,
            "expiresAt"=EXCLUDED."expiresAt",scopes=EXCLUDED.scopes,status='CONNECTED',"authorizedAt"=NOW(),"updatedAt"=NOW()'''),
            {'id': uuid4().hex, 'account': body.accountId, 'label': label or f'Zoom account {body.accountId[-4:]}',
             'actor': principal.subject, 'credentials': seal(credentials),
             'expires': datetime.now(timezone.utc) + timedelta(seconds=expires), 'scopes': 'server-to-server'})
    return {'message': 'Zoom account connected'}


class Deactivate(StrictBody):
    id: str = Field(min_length=1, max_length=200)
    action: Literal['deactivate', 'remove']


@router.patch('/accounts')
def deactivate(body: Deactivate, principal: Admin):
    """Pause (deactivate) or remove an account. Both erase its stored keys immediately.

    Remove deletes the account when nothing refers to it; otherwise it is hidden (status
    REMOVED) so past classes and recordings keep working. Adding the same Zoom account
    again brings it back.
    """
    with unit_of_work() as session:
        if body.action == 'deactivate':
            changed = session.execute(text('''UPDATE "ZoomAccount" SET status='INACTIVE',credentials=NULL,"updatedAt"=NOW()
                WHERE id=:id AND status<>'REMOVED' RETURNING id'''), {'id': body.id}).first()
            if not changed:
                raise HTTPException(404, 'Zoom account not found')
            return {'message': 'Account paused. Its keys were erased; past classes are kept.'}
        if not row(session, 'SELECT id FROM "ZoomAccount" WHERE id=:id FOR UPDATE', {'id': body.id}):
            raise HTTPException(404, 'Zoom account not found')
        used = row(session, 'SELECT 1 AS used FROM "ZoomSession" WHERE "accountId"=:id LIMIT 1', {'id': body.id})
        if not used and session.execute(text('''SELECT to_regclass('"ClassRecording"') IS NOT NULL''')).scalar():
            used = row(session, 'SELECT 1 AS used FROM "ClassRecording" WHERE "zoomAccountId"=:id LIMIT 1', {'id': body.id})
        if used:
            session.execute(text('''UPDATE "ZoomAccount" SET status='REMOVED',credentials=NULL,"updatedAt"=NOW() WHERE id=:id'''), {'id': body.id})
        else:
            session.execute(text('DELETE FROM "ZoomAccount" WHERE id=:id'), {'id': body.id})
    return {'message': 'Account removed. Past classes and recordings are kept.'}


@router.get('/meeting')
def meeting(principal: Admin, accountId: Annotated[str, Query(min_length=1, max_length=200)], meetingId: Annotated[str, Query(pattern=r'^\d{9,11}$')]):
    data = zoom_get(accountId, '/meetings/' + meetingId)
    if not isinstance(data, dict) or not isinstance(data.get('topic'), str) or not isinstance(data.get('type'), int):
        raise HTTPException(502, 'Invalid Zoom meeting response')
    result = {k: data[k] for k in ('topic', 'type', 'start_time', 'duration') if k in data}
    if isinstance(data.get('occurrences'), list):
        result['occurrences'] = [{k: item[k] for k in ('occurrence_id', 'start_time', 'duration', 'status') if k in item} for item in data['occurrences'] if isinstance(item, dict)]
    return result


class ClassBody(StrictBody):
    accountId: str = Field(min_length=1, max_length=200)
    trainingBatchId: int = Field(gt=0, strict=True)
    trainerId: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    meetingId: str = Field(pattern=r'^\d{9,11}$')
    occurrenceId: str | None = Field(default=None, max_length=100)
    scheduledStart: AwareDatetime
    durationMinutes: int = Field(ge=1, le=1440, strict=True)


@router.post('/sessions', status_code=201)
def create_session(body: ClassBody, principal: Admin):
    meeting = zoom_get(body.accountId, '/meetings/' + body.meetingId)
    if not isinstance(meeting, dict) or str(meeting.get('id')) != body.meetingId or not isinstance(meeting.get('host_id'), str):
        raise HTTPException(400, 'Zoom returned a different meeting')
    host = zoom_get(body.accountId, '/users/' + quote(meeting['host_id'], safe=''))
    url = urlparse(meeting.get('join_url', ''))
    if url.scheme != 'https' or not url.hostname or not (url.hostname == 'zoom.us' or url.hostname.endswith('.zoom.us')) or url.username or url.password:
        raise HTTPException(400, 'Unsupported Zoom join URL')
    if meeting.get('type') == 8:
        found = False
        for item in meeting.get('occurrences', []):
            try:
                found |= item['occurrence_id'] == body.occurrenceId and item['status'] == 'available' and datetime.fromisoformat(item['start_time'].replace('Z', '+00:00')) == body.scheduledStart
            except (KeyError, ValueError, TypeError):
                continue
        if not found:
            raise HTTPException(400, 'Choose an available occurrence ID and its exact scheduled start')
    elif body.occurrenceId:
        raise HTTPException(400, 'This meeting does not use a fixed occurrence ID')
    params = body.model_dump()
    params.update(id=uuid4().hex, occurrenceId=body.occurrenceId or None, scheduledStart=body.scheduledStart.astimezone(timezone.utc).replace(tzinfo=None), hostId=meeting['host_id'], joinUrl=meeting['join_url'], createdBy=principal.subject)
    try:
        with unit_of_work() as session:
            account = row(session, 'SELECT status,"zoomAccountId" FROM "ZoomAccount" WHERE id=:id FOR UPDATE', {'id': body.accountId})
            if not account or account['status'] != 'CONNECTED' or account['zoomAccountId'] != host.get('account_id'):
                raise HTTPException(409, 'The meeting host does not belong to this connected account')
            batch = row(session, '''SELECT b.id,b."trainingProgramId" FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
                WHERE b.id=:id AND b.status IN ('UPCOMING','RUNNING') AND NOT p.archived FOR SHARE OF b,p''', {'id': body.trainingBatchId})
            if not batch:
                raise HTTPException(409, 'Select an available training batch')
            trainer = row(session, '''SELECT t."userId" FROM "TrainerProfile" t WHERE t."userId"=:trainer AND t.active AND
                (EXISTS(SELECT 1 FROM "TrainerBatchAssignment" WHERE "trainerId"=t."userId" AND "trainingBatchId"=:batch)
                OR EXISTS(SELECT 1 FROM "TrainerProgramAssignment" WHERE "trainerId"=t."userId" AND "trainingProgramId"=:program)) FOR SHARE OF t''',
                {'trainer': body.trainerId, 'batch': body.trainingBatchId, 'program': batch['trainingProgramId']})
            if not trainer:
                raise HTTPException(409, 'Assign this trainer to the batch or its training program first')
            session.execute(text('''INSERT INTO "ZoomSession" (id,"accountId","trainingBatchId","trainerId",title,"meetingId","occurrenceId","scheduledStart","durationMinutes","hostId","joinUrl","createdBy","createdAt","updatedAt")
                VALUES (:id,:accountId,:trainingBatchId,:trainerId,:title,:meetingId,:occurrenceId,:scheduledStart,:durationMinutes,:hostId,:joinUrl,:createdBy,NOW(),NOW())'''), params)
    except IntegrityError:
        raise HTTPException(409, 'A class already exists at that time, or its batch/trainer is no longer available') from None
    return {'id': params['id']}


class MatchBody(StrictBody):
    eventId: str = Field(min_length=1, max_length=200)
    sessionId: str = Field(min_length=1, max_length=200)


@router.post('/match-event')
def match_event(body: MatchBody, principal: Admin):
    try:
        with unit_of_work() as session:
            event = row(session, 'SELECT * FROM "ZoomWebhookEvent" WHERE id=:id', {'id': body.eventId})
            item = row(session, '''SELECT s.*,a."zoomAccountId" FROM "ZoomSession" s JOIN "ZoomAccount" a ON a.id=s."accountId" WHERE s.id=:id FOR UPDATE OF s''', {'id': body.sessionId})
            if not event or not item or not event['meetingUuid'] or event['meetingId'] != item['meetingId'] or event['zoomAccountId'] != item['zoomAccountId'] or (item['meetingUuid'] and item['meetingUuid'] != event['meetingUuid']):
                raise HTTPException(409, 'Account or meeting mismatch, or this instance is already linked')
            if not item['meetingUuid']:
                session.execute(text('UPDATE "ZoomSession" SET "meetingUuid"=:uuid,"matchedBy"=:actor,"matchedAt"=NOW(),"updatedAt"=NOW() WHERE id=:id'), {'uuid': event['meetingUuid'], 'actor': principal.subject, 'id': body.sessionId})
    except IntegrityError:
        raise HTTPException(409, 'This meeting instance is already linked to another class') from None
    return {'message': 'Meeting instance linked. Recording transfer is not enabled yet.'}


@router.get('/overview')
def overview(principal: Admin):
    configured = True
    try:
        zoom_config()
    except HTTPException:
        configured = False
    keysReady = True  # Server-to-Server accounts need only the encryption key, not a public callback.
    try:
        encryption_key()
    except HTTPException:
        keysReady = False
    with unit_of_work() as session:
        def rows(sql):
            return [dict(item) for item in session.execute(text(sql)).mappings()]
        accounts = rows('''SELECT a.id,a.label,a."zoomAccountId",a.status,
            CASE WHEN a.scopes='server-to-server' THEN 'keys' ELSE 'sign-in' END AS method,
            a."authorizedAt",(SELECT count(*) FROM "ZoomSession" s WHERE s."accountId"=a.id)::int AS classes
            FROM "ZoomAccount" a WHERE a.status<>'REMOVED' ORDER BY a."createdAt" DESC''')
        stats = {}
        if accounts and session.execute(text('''SELECT to_regclass('"ClassRecording"') IS NOT NULL''')).scalar():
            stats = {item['id']: item for item in rows('''SELECT "zoomAccountId" AS id,
                count(*) FILTER (WHERE status='READY')::int AS ready,
                count(*) FILTER (WHERE status='WAITING')::int AS waiting,
                max("recordedAt") AS "lastRecording" FROM "ClassRecording" GROUP BY "zoomAccountId"''')}
        for item in accounts:
            found = stats.get(item['id'], {})
            item.update(recordings=found.get('ready', 0), waiting=found.get('waiting', 0), lastRecording=found.get('lastRecording'))
            for key in ('authorizedAt', 'lastRecording'):
                if item[key]:
                    item[key] = item[key].replace(tzinfo=timezone.utc)
        batches = rows('''SELECT b.id::text AS value,b.name || ' · ' || p.title AS label FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" WHERE b.status IN ('UPCOMING','RUNNING') AND NOT p.archived''')
        trainers = rows('SELECT t."userId" AS value,u.name AS label FROM "TrainerProfile" t JOIN "User" u ON u.id=t."userId" WHERE t.active')
        sessions = rows('''SELECT s.id,s.title,s."accountId",s."meetingId",s."meetingUuid",s."scheduledStart",b.name AS batch FROM "ZoomSession" s JOIN "TrainingBatch" b ON b.id=s."trainingBatchId" ORDER BY s."scheduledStart" DESC LIMIT 100''')
        events = rows('SELECT id,event,"zoomAccountId","meetingId","meetingUuid","occurredAt" FROM "ZoomWebhookEvent" ORDER BY "receivedAt" DESC LIMIT 100')
    for item in sessions:
        item['scheduledStart'] = item['scheduledStart'].replace(tzinfo=timezone.utc)
    for item in events:
        item['occurredAt'] = item['occurredAt'].replace(tzinfo=timezone.utc)
    return dict(configured=configured, keysReady=keysReady, webhookConfigured=bool(get_settings().zoom_webhook_secret_token), accounts=accounts, batches=batches, trainers=trainers, sessions=sessions, events=events)
