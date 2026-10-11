import hashlib
import hmac
import json
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import text
from .config import get_settings
from .orm import unit_of_work
from .zoom_security import verify_webhook

router = APIRouter(prefix='/api/lms/zoom', tags=['Zoom'])


def normalize_event(data):
    def string(value, maximum=200):
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise ValueError()
        return value

    def identifier(value):
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return str(value)
        return string(value)

    event = data['event']
    if event not in ('recording.completed', 'meeting.ended', 'app_deauthorized'):
        raise ValueError()
    timestamp = data['event_ts']
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise ValueError()
    occurred = datetime.fromtimestamp(timestamp / 1000, timezone.utc)
    payload = data['payload']
    account = string(payload['account_id'])
    obj = payload.get('object')
    if event != 'app_deauthorized' and not obj:
        raise ValueError()
    files, meeting_id, uuid, host = [], None, None, None
    if obj is not None:
        meeting_id, uuid = identifier(obj['id']), string(obj['uuid'])
        host = obj.get('host_id')
        if host is not None and (not isinstance(host, str) or len(host) > 200):
            raise ValueError()
        raw_files = obj.get('recording_files', [])
        if not isinstance(raw_files, list) or len(raw_files) > 1000:
            raise ValueError()
        for item in raw_files:
            file = {'id': identifier(item['id'])}
            for key, maximum in (('file_type', 50), ('recording_type', 100), ('status', 50)):
                if key in item:
                    if not isinstance(item[key], str) or len(item[key]) > maximum:
                        raise ValueError()
                    file[key] = item[key]
            files.append(file)
    # Zoom recording identifiers are ASCII UUIDs; preserve the existing JS hash layout.
    files.sort(key=lambda item: item['id'])
    normalized = dict(event=event, zoomAccountId=account, meetingId=meeting_id, meetingUuid=uuid,
        occurredAt=occurred.isoformat(timespec='milliseconds').replace('+00:00', 'Z'), metadata={'hostId': host, 'files': files})
    digest = hashlib.sha256(json.dumps(normalized, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    return dict(id=digest, **normalized)


def store_event(event):
    values = {**event, 'metadata': json.dumps(event['metadata'])}
    with unit_of_work() as session:
        session.execute(text('''INSERT INTO "ZoomWebhookEvent" (id,event,"zoomAccountId","meetingId","meetingUuid","occurredAt",metadata,"receivedAt")
            VALUES (:id,:event,:zoomAccountId,:meetingId,:meetingUuid,:occurredAt,CAST(:metadata AS jsonb),NOW()) ON CONFLICT (id) DO NOTHING'''), values)
        if event['event'] == 'app_deauthorized':
            session.execute(text('''UPDATE "ZoomAccount" SET status='RECONNECT_REQUIRED',credentials=NULL,"updatedAt"=NOW()
                WHERE "zoomAccountId"=:zoomAccountId AND "authorizedAt"<=CAST(:occurredAt AS timestamp)'''), values)


@router.post('/webhook')
async def webhook(request: Request):
    secret = get_settings().zoom_webhook_secret_token
    if not secret:
        raise HTTPException(503, 'Zoom webhook is not configured')
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > 1024 * 1024:
            raise HTTPException(413, 'Webhook is too large')
        chunks.append(chunk)
    raw = b''.join(chunks)
    if not verify_webhook(raw, request.headers.get('x-zm-request-timestamp', ''), request.headers.get('x-zm-signature', ''), secret):
        raise HTTPException(401, 'Invalid Zoom signature')
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        if data.get('event') == 'endpoint.url_validation':
            token = data['payload']['plainToken']
            if not isinstance(token, str) or not 1 <= len(token) <= 1000:
                raise ValueError()
            return {'plainToken': token, 'encryptedToken': hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()}
        if data.get('event') not in ('recording.completed', 'meeting.ended', 'app_deauthorized'):
            return Response(status_code=204)
        event = normalize_event(data)
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        raise HTTPException(400, 'Invalid Zoom event') from None
    # Run synchronous database work outside the event loop.
    from starlette.concurrency import run_in_threadpool
    await run_in_threadpool(store_event, event)
    return Response(status_code=204)
