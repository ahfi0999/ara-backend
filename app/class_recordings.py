"""Class recordings: Zoom cloud recording -> Vimeo, automatically.

Every few minutes (or on "Check now") each connected Zoom account is asked for new cloud
recordings, and Vimeo is asked to *pull* every new MP4 straight from Zoom (nothing passes
through this server) into the Zoom account's folder. Admins then put a recording into a
course lesson from the lesson's "Add link" picker. A recording whose meeting was added as a
class of a batch (ZoomSession meeting ID and start time) is also shown to that batch's
trainees once Vimeo has finished processing. "Not a class" sets a recording aside. Zoom
accounts can be added and removed freely; Vimeo copies stay.
"""
import asyncio
import hmac
import re
import logging
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Annotated
from uuid import uuid4
import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, authenticate, require_permission
from .config import get_settings
from .database import lms_connection
from .trainee_access import access_restricted
from .zoom_client import Reauthorize, account_token, zoom_get_with_token

log = logging.getLogger(__name__)
router = APIRouter(prefix='/api/lms', tags=['Class recordings'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]
Trainer = Annotated[Principal, Depends(require_permission('read:assigned-training'))]
Learner = Annotated[Principal, Depends(require_permission('read:my-training'))]
VIMEO = 'https://api.vimeo.com'
PREFERRED = ['shared_screen_with_speaker_view', 'shared_screen_with_gallery_view', 'speaker_view',
             'shared_screen', 'active_speaker', 'gallery_view']


# ---------- Vimeo ----------

def vimeo_token() -> str:
    from .vimeo_settings import vimeo_config  # Admin -> Setup -> Vimeo, else the settings file
    token = vimeo_config()[0]
    if not token:
        raise HTTPException(503, 'Connect Vimeo in Admin -> Setup -> Vimeo to copy recordings')
    return token


def vimeo(method: str, path: str, json=None):
    response = httpx.request(method, VIMEO + path, json=json, timeout=30, follow_redirects=False, headers={
        'Authorization': 'bearer ' + vimeo_token(), 'Content-Type': 'application/json',
        'Accept': 'application/vnd.vimeo.*+json;version=3.4'})
    if response.status_code >= 400:
        try:
            detail = response.json().get('error') or response.json().get('developer_message')
        except Exception:
            detail = None
        raise HTTPException(502, f'Vimeo: {detail or response.status_code}')
    return response.json() if response.content else {}


def vimeo_pull(link: str, name: str) -> dict:
    """Ask Vimeo to fetch the file itself. Private where the plan allows it, else unlisted."""
    upload = {'approach': 'pull', 'link': link}
    try:
        video = vimeo('POST', '/me/videos', {'upload': upload, 'name': name, 'privacy': {
            'view': 'disable', 'embed': 'whitelist', 'download': False}})
        from .vimeo_settings import vimeo_config
        for domain in vimeo_config()[1]:
            try:
                vimeo('PUT', f"{video['uri']}/privacy/domains/{domain}")
            except HTTPException:
                log.warning('Could not allow embedding on %s', domain)
        return video
    except HTTPException as error:
        if 'privacy' not in str(error.detail).lower() and 'upgrade' not in str(error.detail).lower():
            raise
    # Free plans cannot hide videos or restrict domains: fall back to an unlisted link.
    return vimeo('POST', '/me/videos', {'upload': upload, 'name': name, 'privacy': {'view': 'unlisted'}})


def vimeo_inventory() -> dict[str, str | None]:
    """Every video in the Vimeo account: uri -> thumbnail base link (100 per request)."""
    out, page = {}, 1
    while True:
        data = vimeo('GET', f'/me/videos?per_page=100&page={page}&fields=uri,pictures.base_link')
        for v in data.get('data', []):
            out[v['uri']] = (v.get('pictures') or {}).get('base_link')
        if not (data.get('paging') or {}).get('next') or page >= 200:
            return out
        page += 1


def reconcile_vimeo(summary: dict):
    """Videos deleted in Vimeo stop showing to trainees; restored ones come back."""
    try:
        alive = vimeo_inventory()
    except HTTPException as error:
        summary['errors'].append(str(error.detail))
        return
    with lms_connection() as db:
        gone = db.execute('''UPDATE "ClassRecording" SET status='FAILED',error='Deleted in Vimeo',"updatedAt"=now()
            WHERE status='READY' AND "vimeoUri" IS NOT NULL AND NOT ("vimeoUri" = ANY(%s)) RETURNING id''',
            (list(alive),)).fetchall()
        back = db.execute('''UPDATE "ClassRecording" SET status='READY',error=NULL,"updatedAt"=now()
            WHERE status='FAILED' AND error='Deleted in Vimeo' AND "vimeoUri" = ANY(%s) RETURNING id''',
            (list(alive),)).fetchall()
    summary['deleted'] = len(gone)
    summary['restored'] = len(back)


# ---------- Vimeo folders ----------
# [<root folder> /] <Zoom account> / <meeting topic> · <meeting ID>
# Each Zoom account is a top-level folder, or sits under VIMEO_ROOT_FOLDER when that is set
# (a test environment sharing the Vimeo account). Every recording of a recurring meeting
# (same Zoom meeting ID) lands in the same folder.
_folders: dict[tuple, str] = {}


def _children(parent_uri: str | None) -> list[dict]:
    """Folders directly under a parent (or at the top level), as {'uri','name'}."""
    out, page = [], 1
    while True:
        if parent_uri:
            data = vimeo('GET', f'{parent_uri}/items?type=folder&per_page=100&page={page}&fields=folder.uri,folder.name')
            out += [d['folder'] for d in data.get('data', []) if isinstance(d, dict) and d.get('folder')]
        else:
            data = vimeo('GET', f'/me/projects?per_page=100&page={page}&fields=uri,name,metadata.connections.parent_folder')
            out += [d for d in data.get('data', [])
                    if not ((d.get('metadata') or {}).get('connections') or {}).get('parent_folder')]
        if not (data.get('paging') or {}).get('next'):
            return out
        page += 1


def ensure_folder(name: str, parent_uri: str | None = None, match=None) -> str:
    """Find a folder by name (or by `match`) under the parent; create it when missing."""
    key = (parent_uri, match.__name__ if match else name)
    if key in _folders:
        return _folders[key]
    found = next((f for f in _children(parent_uri) if (match(f['name']) if match else f['name'] == name)), None)
    if not found:
        body = {'name': name[:128]}
        if parent_uri:
            body['parent_folder_uri'] = parent_uri
        found = vimeo('POST', '/me/projects', body)
    _folders[key] = found['uri']
    return found['uri']


def file_video(video_uri: str, account_label: str, meeting_id: str, topic: str) -> str:
    """Move a video into its account and meeting folder. Returns the folder path."""
    root_name = get_settings().vimeo_root_folder.strip()[:100]
    root = ensure_folder(root_name) if root_name else None
    account = ensure_folder((account_label or 'Zoom account')[:100], root)
    suffix = f' · {meeting_id}'
    def same_meeting(name):  # the meeting ID decides; the topic may change between sessions
        return name.endswith(suffix)
    same_meeting.__name__ = f'meeting-{meeting_id}'
    meeting = ensure_folder(f'{(topic or "Live class")[:100]}{suffix}', account, match=same_meeting)
    vimeo('PUT', f"{meeting}/videos/{video_uri.rsplit('/', 1)[-1]}")
    return f"{root_name + ' / ' if root_name else ''}{account_label} / {topic}{suffix}"


def organize_all() -> dict:
    """File every copied recording into its folder (safe to run again)."""
    done, errors = 0, []
    with lms_connection() as db:
        rows = db.execute('''SELECT r."vimeoUri",r."meetingId",r.topic,a.label FROM "ClassRecording" r
            JOIN "ZoomAccount" a ON a.id=r."zoomAccountId" WHERE r."vimeoUri" IS NOT NULL AND r.status<>'DELETED' ''').fetchall()
    for row in rows:
        try:
            file_video(row['vimeoUri'], row['label'], row['meetingId'], row['topic'])
            done += 1
        except HTTPException as error:
            errors.append(str(error.detail))
    return {'filed': done, 'errors': errors[:5]}


# ---------- Zoom ----------

def list_recordings(account_id: str) -> tuple[list[dict], str]:
    """Cloud recordings from the last N days for one connected account (account-wide when allowed)."""
    token = account_token(account_id)
    days = max(1, min(get_settings().recording_lookback_days, 180))
    today = datetime.now(timezone.utc).date()
    meetings, seen = [], set()
    # Zoom allows at most one month per request.
    start = today - timedelta(days=days)
    while start <= today:
        end = min(start + timedelta(days=29), today)
        for base in ('/accounts/me/recordings', '/users/me/recordings'):
            try:
                page = ''
                while True:
                    data = zoom_get_with_token(f'{base}?from={start}&to={end}&page_size=300'
                                               + (f'&next_page_token={page}' if page else ''), token)
                    for meeting in data.get('meetings', []):
                        if meeting.get('uuid') not in seen:
                            seen.add(meeting.get('uuid'))
                            meetings.append(meeting)
                    page = data.get('next_page_token') or ''
                    if not page:
                        break
                break  # this base worked for the account
            except (HTTPException, Reauthorize):
                continue
        start = end + timedelta(days=1)
    return meetings, token


def best_file(meeting: dict):
    files = [f for f in meeting.get('recording_files', []) if f.get('file_type') == 'MP4' and f.get('download_url')]
    if not files or any(f.get('status') not in (None, 'completed') for f in files):
        return None  # still processing in Zoom
    files.sort(key=lambda f: PREFERRED.index(f.get('recording_type')) if f.get('recording_type') in PREFERRED else 99)
    return files[0]


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc).replace(tzinfo=None)


BATCH_CODE = re.compile(r'\[ARA-B(\d+)\]')


def match_by_code(db, topic: str):
    """Safety net for meetings created directly in Zoom: a batch code like [ARA-B6] in the topic."""
    found = BATCH_CODE.search(topic or '')
    if not found:
        return None
    batch = db.execute('SELECT id FROM "TrainingBatch" WHERE id=%s', (int(found.group(1)),)).fetchone()
    return {'id': None, 'trainingBatchId': batch['id']} if batch else None


def match_session(db, meeting_id: str, started: datetime):
    """The scheduled class this recording belongs to: same meeting ID, start within 12 hours."""
    return db.execute('''SELECT id,"trainingBatchId" FROM "ZoomSession" WHERE "meetingId"=%s
        AND "scheduledStart" BETWEEN %s AND %s
        ORDER BY abs(extract(epoch FROM ("scheduledStart"-%s))) LIMIT 1''',
        (meeting_id, started - timedelta(hours=12), started + timedelta(hours=12), started)).fetchone()


def table_ready(db) -> bool:
    return bool(db.execute('SELECT to_regclass(\'"ClassRecording"\') AS n').fetchone()['n'])


# ---------- The sync ----------

LAST_SYNC: dict = {}  # when the last check ran and what it did (shown on Setup -> Vimeo)


# Rows whose video takes space in Vimeo now: copying, or copied and not deleted there.
IN_VIMEO = '''(status='UPLOADING' OR ("vimeoUri" IS NOT NULL AND status<>'DELETED'
    AND error IS DISTINCT FROM 'Deleted in Vimeo'))'''


def sync_recordings(limit: int | None = None) -> dict:
    """Find new recordings, start Vimeo copies, and finish ones Vimeo has processed."""
    summary = _sync(limit)
    LAST_SYNC.clear()
    LAST_SYNC.update(at=datetime.now(timezone.utc).isoformat(), **{k: v for k, v in summary.items() if k != 'errors'},
                     errors=summary['errors'][:3])
    return summary


def _sync(limit: int | None) -> dict:
    began = monotonic()
    summary = {'accounts': 0, 'found': 0, 'started': 0, 'ready': 0, 'failed': 0, 'named': 0, 'held': 0,
               'errors': []}
    with lms_connection() as db:
        if not table_ready(db):
            raise HTTPException(409, 'Class recordings have not been enabled for this environment')
        accounts = db.execute('''SELECT id,label FROM "ZoomAccount" WHERE status='CONNECTED' ''').fetchall()
    vimeo_token()  # nothing is claimed until Vimeo is configured
    from .vimeo_settings import video_limit
    cap = video_limit()  # 0 in production; dev keeps only a couple of test videos in Vimeo
    for account in accounts:
        summary['accounts'] += 1
        try:
            meetings, token = list_recordings(account['id'])
        except HTTPException as error:
            summary['errors'].append(f"{account['label']}: {error.detail}")
            continue
        for meeting in meetings:
            file = best_file(meeting)
            if not file or not meeting.get('uuid') or not meeting.get('start_time'):
                continue
            if limit is not None and summary['started'] + summary['failed'] >= limit:
                break  # a small first run, e.g. to check quality and privacy
            summary['found'] += 1
            started = parse_time(meeting['start_time'])
            topic = (meeting.get('topic') or 'Live class')[:200]
            with lms_connection() as db:
                session = match_session(db, str(meeting.get('id')), started) or match_by_code(db, topic)
                # Every recording is copied to Vimeo. A meeting added as a class also gets its batch,
                # so that batch's trainees see it; anything else is added to lessons by an admin.
                db.execute('''INSERT INTO "ClassRecording" (id,"zoomAccountId","meetingUuid","meetingId",topic,
                      "recordedAt","durationMinutes","sessionId","trainingBatchId",status)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'WAITING') ON CONFLICT ("meetingUuid") DO NOTHING''',
                    (uuid4().hex, account['id'], meeting['uuid'], str(meeting.get('id')), topic, started,
                     meeting.get('duration'), session['id'] if session else None,
                     session['trainingBatchId'] if session else None))
                # Claim atomically: a new recording, or a failed copy to retry. "Not a class" stays out,
                # and so does everything once this environment holds its Vimeo limit.
                claimed = db.execute(f'''UPDATE "ClassRecording" SET status='UPLOADING',error=NULL,"updatedAt"=now()
                    WHERE "meetingUuid"=%s AND "vimeoUri" IS NULL AND status IN ('WAITING','FAILED')
                      AND (%s=0 OR (SELECT count(*) FROM "ClassRecording" WHERE {IN_VIMEO}) < %s)
                    RETURNING id''', (meeting['uuid'], cap, cap)).fetchone()
                if not claimed and cap and db.execute('''SELECT 1 FROM "ClassRecording" WHERE "meetingUuid"=%s
                        AND "vimeoUri" IS NULL AND status IN ('WAITING','FAILED')''', (meeting['uuid'],)).fetchone():
                    summary['held'] += 1
            if not claimed:
                continue
            sep = '&' if '?' in file['download_url'] else '?'
            try:
                video = vimeo_pull(f"{file['download_url']}{sep}access_token={token}",
                                   f"{topic} · {started:%d %b %Y}")
                try:
                    file_video(video['uri'], account['label'], str(meeting.get('id')), topic)
                except HTTPException as error:  # a folder problem must not lose the upload
                    summary['errors'].append(f"Folder: {error.detail}")
                with lms_connection() as db:
                    db.execute('''UPDATE "ClassRecording" SET "vimeoUri"=%s,"playerUrl"=%s,status='PROCESSING',
                        error=NULL,"updatedAt"=now() WHERE id=%s''',
                        (video.get('uri'), video.get('player_embed_url'), claimed['id']))
                summary['started'] += 1
            except HTTPException as error:
                with lms_connection() as db:
                    db.execute('''UPDATE "ClassRecording" SET status='FAILED',error=%s,"updatedAt"=now() WHERE id=%s''',
                               (str(error.detail)[:500], claimed['id']))
                summary['failed'] += 1
    if summary['held']:
        summary['errors'].insert(0, f"Not copied: this environment keeps at most {cap} videos in Vimeo")
    # Vimeo processing: mark finished copies ready.
    with lms_connection() as db:
        pending = db.execute('''SELECT id,"vimeoUri" FROM "ClassRecording" WHERE status='PROCESSING' ''').fetchall()
    for item in pending:
        try:
            video = vimeo('GET', f"{item['vimeoUri']}?fields=uri,player_embed_url,transcode.status,upload.status")
        except HTTPException as error:
            summary['errors'].append(str(error.detail))
            continue
        state = (video.get('transcode') or {}).get('status')
        upload = (video.get('upload') or {}).get('status')
        with lms_connection() as db:
            if state == 'complete':
                db.execute('''UPDATE "ClassRecording" SET status='READY',"playerUrl"=COALESCE(%s,"playerUrl"),"updatedAt"=now()
                    WHERE id=%s''', (video.get('player_embed_url'), item['id']))
                summary['ready'] += 1
            elif state == 'error' or upload == 'error':
                db.execute('''UPDATE "ClassRecording" SET status='FAILED',error='Vimeo could not process this video',
                    "updatedAt"=now() WHERE id=%s''', (item['id'],))
                summary['failed'] += 1
    reconcile_vimeo(summary)
    # Suggested names for the "Add link" picker (Setup -> AI), a few per run and only while time is left.
    try:
        from .topic_suggestions import name_recordings
        summary['named'] = name_recordings(deadline=began + 25)
    except Exception as error:  # naming must never stop the copies
        summary['errors'].append(f"Naming: {getattr(error, 'detail', type(error).__name__)}")
    return summary


async def background_sync():
    """Optional in-process schedule (RECORDING_SYNC_MINUTES > 0). Deployed setups can call sync instead."""
    minutes = get_settings().recording_sync_minutes
    if minutes <= 0:
        return
    while True:
        try:
            result = await asyncio.to_thread(sync_recordings)
            log.info('Recording sync: %s', {k: v for k, v in result.items() if k != 'errors'})
        except Exception as error:  # keep the loop alive; the next run retries
            log.warning('Recording sync failed: %s', getattr(error, 'detail', type(error).__name__))
        await asyncio.sleep(minutes * 60)


# ---------- API ----------

_FIELDS = '''r.id,r.topic,r."recordedAt",r."durationMinutes",r.status,r.error,r.hidden,r."playerUrl",
    r."trainingBatchId" AS "batchId",b.name AS "batchName",b."trainingProgramId" AS "courseId",p.title AS "courseTitle",
    a.label AS "zoomAccount"'''
_JOINS = '''FROM "ClassRecording" r LEFT JOIN "TrainingBatch" b ON b.id=r."trainingBatchId"
    LEFT JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" LEFT JOIN "ZoomAccount" a ON a.id=r."zoomAccountId"'''


def _vimeo_ready() -> bool:
    from .vimeo_settings import vimeo_config
    return bool(vimeo_config()[0])


# Course lessons whose video link points at this recording's Vimeo video (matched on the video
# number, so pasted vimeo.com/<id> links count as well as the player links the picker fills in).
_LESSON_USES = '''LEFT JOIN LATERAL (
    SELECT coalesce(json_agg(json_build_object('courseId',p.id,'course',p.title,'module',m.title,'topic',t.title)
             ORDER BY p.title,m.title,t.title),'[]'::json) AS "usedIn"
    FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId" JOIN "TrainingProgram" p ON p.id=m."trainingProgramId"
    WHERE r."vimeoUri" IS NOT NULL AND t."videoLink" ILIKE '%%vimeo%%'
      AND t."videoLink" ~ ('(^|[^0-9])' || split_part(r."vimeoUri",'/',3) || '([^0-9]|$)')) u ON true'''


@router.get('/zoom/recordings')
def admin_recordings(principal: Admin):
    with lms_connection() as db:
        if not table_ready(db):
            return {'available': False, 'vimeoReady': _vimeo_ready(), 'items': []}
        items = db.execute(f'''SELECT {_FIELDS},r."zoomAccountId",u."usedIn" {_JOINS} {_LESSON_USES}
            WHERE r.status<>'DELETED' ORDER BY r."recordedAt" DESC LIMIT 500''').fetchall()
    return {'available': True, 'vimeoReady': _vimeo_ready(), 'items': items}


@router.post('/zoom/recordings/sync')
def admin_sync(principal: Admin, limit: int | None = None):
    return sync_recordings(limit if limit and limit > 0 else None)


def _scheduler(request: Request):
    """Same rule as the other scheduled jobs: Authorization: Bearer <CRON_SECRET>."""
    secret = get_settings().cron_secret.strip()
    if not secret:
        raise HTTPException(503, 'Scheduler is not configured')
    match = re.fullmatch(r'Bearer\s+(.+)', request.headers.get('authorization', ''), re.I)
    if not match or not hmac.compare_digest(match[1].strip().encode(), secret.encode()):
        raise HTTPException(401, 'Unauthorized')


@router.api_route('/cron/recordings', methods=['GET', 'POST'], dependencies=[Depends(_scheduler)])
def scheduled_sync():
    """For serverless hosting (e.g. Lambda), where the in-process loop cannot run:
    call this every 10 minutes from the scheduler."""
    result = sync_recordings()
    return {k: v for k, v in result.items() if k != 'errors'} | {'errors': len(result['errors'])}


class RecordingUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    trainingBatchId: int | None = Field(default=None, gt=0)
    hidden: bool | None = None
    notAClass: bool | None = None


@router.patch('/zoom/recordings/{recording_id}')
def admin_update(recording_id: str, body: RecordingUpdate, principal: Admin, background: BackgroundTasks):
    copy = False
    with lms_connection() as db:
        row = db.execute('SELECT status,"vimeoUri" FROM "ClassRecording" WHERE id=%s FOR UPDATE', (recording_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Recording not found')
        if body.notAClass is True:
            # Set aside: never copied (or no longer shown, if it was already copied).
            db.execute('''UPDATE "ClassRecording" SET status='IGNORED',"trainingBatchId"=NULL,"updatedAt"=now()
                WHERE id=%s''', (recording_id,))
            return {'message': 'Marked as not a class'}
        if body.notAClass is False and row['status'] == 'IGNORED':
            db.execute('''UPDATE "ClassRecording" SET status=CASE WHEN "vimeoUri" IS NULL THEN 'WAITING' ELSE 'READY' END,
                "updatedAt"=now() WHERE id=%s''', (recording_id,))
            copy = row['vimeoUri'] is None  # never copied while set aside: copy it now
        if body.trainingBatchId is not None:
            if not db.execute('SELECT 1 FROM "TrainingBatch" WHERE id=%s', (body.trainingBatchId,)).fetchone():
                raise HTTPException(404, 'Batch not found')
            db.execute('''UPDATE "ClassRecording" SET "trainingBatchId"=%s,
                status=CASE WHEN status='IGNORED' THEN (CASE WHEN "vimeoUri" IS NULL THEN 'WAITING' ELSE 'READY' END) ELSE status END,
                "updatedAt"=now() WHERE id=%s''', (body.trainingBatchId, recording_id))
            copy = row['vimeoUri'] is None
        if body.hidden is not None:
            db.execute('UPDATE "ClassRecording" SET hidden=%s,"updatedAt"=now() WHERE id=%s', (body.hidden, recording_id))
    if copy:
        background.add_task(_quiet_sync)  # start the Vimeo copy now instead of at the next check
    return {'message': 'Recording updated'}


@router.delete('/zoom/recordings/{recording_id}')
def admin_delete(recording_id: str, principal: Admin):
    """Delete a recording's Vimeo copy (it goes to Vimeo's trash for 30 days) to free space.

    Refused while a course lesson links to it or a batch can watch it, so nothing in use breaks.
    The row stays as DELETED so the next Zoom check does not copy it again.
    """
    with lms_connection() as db:
        row = db.execute(f'''SELECT r.id,r.status,r."vimeoUri",r."trainingBatchId",r.hidden,u."usedIn"
            FROM "ClassRecording" r {_LESSON_USES} WHERE r.id=%s''', (recording_id,)).fetchone()
        if not row or row['status'] == 'DELETED':
            raise HTTPException(404, 'Recording not found')
        if row['usedIn']:
            first = row['usedIn'][0]
            more = len(row['usedIn']) - 1
            raise HTTPException(409, f"Used in {first['course']} › {first['module']} › {first['topic']}"
                                     f"{f' and {more} more' if more else ''}. Remove it from the lesson first.")
        if row['trainingBatchId'] and not row['hidden'] and row['status'] == 'READY':
            raise HTTPException(409, 'Its batch can still watch it. Turn off "Visible to batch" first.')
        if row['status'] in ('UPLOADING', 'PROCESSING'):
            raise HTTPException(409, 'Still copying to Vimeo. Delete it once it is ready.')
    if row['vimeoUri']:
        response = httpx.delete(VIMEO + row['vimeoUri'], timeout=30, follow_redirects=False, headers={
            'Authorization': 'bearer ' + vimeo_token(), 'Accept': 'application/vnd.vimeo.*+json;version=3.4'})
        if response.status_code in (401, 403):
            raise HTTPException(403, 'The Vimeo token cannot delete videos. Create a Vimeo token with the '
                                     '"Delete" permission and paste it in Setup → Vimeo.')
        if response.status_code >= 400 and response.status_code != 404:  # 404: already gone from Vimeo
            raise HTTPException(502, f'Vimeo could not delete it ({response.status_code}). Please try again.')
    with lms_connection() as db:
        db.execute('''UPDATE "ClassRecording" SET status='DELETED',hidden=true,error=NULL,"updatedAt"=now()
            WHERE id=%s''', (recording_id,))
    return {'message': 'Recording deleted'}


def _quiet_sync():
    try:
        sync_recordings()
    except Exception as error:
        log.warning('Recording copy after an admin change failed: %s', getattr(error, 'detail', type(error).__name__))


@router.get('/trainer/recordings')
def trainer_recordings(principal: Trainer, courseId: int | None = None):
    with lms_connection() as db:
        if not table_ready(db):
            return {'available': False, 'items': []}
        items = db.execute(f'''SELECT {_FIELDS} {_JOINS} WHERE r.status='READY' AND NOT r.hidden AND EXISTS (
            SELECT 1 FROM "TrainerBatchAssignment" t WHERE t."trainerId"=%s AND t."trainingBatchId"=r."trainingBatchId")
            AND (%s::int IS NULL OR b."trainingProgramId"=%s)
            ORDER BY r."recordedAt" DESC LIMIT 200''', (principal.subject, courseId, courseId)).fetchall()
    return {'available': True, 'items': items}


_LEARNER = '''r.status='READY' AND NOT r.hidden AND EXISTS (SELECT 1 FROM "Enrollment" e
    WHERE e."userId"=%s AND e."trainingBatchId"=r."trainingBatchId" AND e.status IN ('ACTIVE','COMPLETED')
      AND (e."expiresAt" IS NULL OR e."expiresAt">now()))'''


@router.get('/trainee/recordings')
def learner_recordings(principal: Learner, courseId: int | None = None):
    with lms_connection() as db:
        if not table_ready(db) or access_restricted(db, principal.subject):
            return {'available': table_ready(db), 'items': []}
        items = db.execute(f'''SELECT {_FIELDS} {_JOINS} WHERE {_LEARNER}
            AND (%s::int IS NULL OR b."trainingProgramId"=%s)
            ORDER BY r."recordedAt" DESC LIMIT 200''', (principal.subject, courseId, courseId)).fetchall()
    for item in items:
        item.pop('error', None)
        item.pop('zoomAccount', None)
    return {'available': True, 'items': items}


@router.get('/trainee/recordings/{recording_id}')
def learner_recording(recording_id: str, principal: Learner):
    with lms_connection() as db:
        if not table_ready(db) or access_restricted(db, principal.subject):
            raise HTTPException(404, 'Recording not found')
        item = db.execute(f'SELECT {_FIELDS} {_JOINS} WHERE r.id=%s AND {_LEARNER}',
                          (recording_id, principal.subject)).fetchone()
    if not item:
        raise HTTPException(404, 'Recording not found')
    item.pop('error', None)
    item.pop('zoomAccount', None)
    return item


@router.get('/training-programs/{program_id}/lesson-recordings')
def lesson_recordings(program_id: int, principal: Annotated[Principal, Depends(authenticate)]):
    """Class recordings an editor can put into a lesson of this course.

    Admins: every recording from every Zoom account (except "Not a class" and ones deleted in
    Vimeo), still-copying ones included so the picker can say "ready in a few minutes"; the UI
    narrows them by Zoom account, then date. Assigned trainers: only ready recordings already
    shared with one of this course's batches (same rule as editing the course).
    """
    from .topic_suggestions import names_ready
    from .trainer_scope import course_editor
    with lms_connection() as db:
        role = course_editor(db, principal, program_id)
        if not table_ready(db):
            return {'items': []}
        # What each class was about, suggested by AI from its captions (Setup -> AI), when known.
        named = ',nullif(r."aiTitle",\'\') AS "aiTitle"' if names_ready(db) else ',NULL AS "aiTitle"'
        if role == 'admin':
            items = db.execute(f'''SELECT {_FIELDS},r."zoomAccountId"{named} {_JOINS} WHERE r.status NOT IN ('IGNORED','DELETED')
                AND r.error IS DISTINCT FROM 'Deleted in Vimeo'
                ORDER BY r."recordedAt" DESC LIMIT 1000''').fetchall()
            return {'items': [{k: item.get(k) for k in ('id', 'topic', 'aiTitle', 'recordedAt', 'durationMinutes', 'batchName',
                                                     'status', 'zoomAccountId', 'zoomAccount')}
                               | {'playerUrl': item['playerUrl'] if item['status'] == 'READY' else None}
                               for item in items]}
        items = db.execute(f'''SELECT {_FIELDS}{named} {_JOINS} WHERE r.status='READY' AND r."playerUrl" IS NOT NULL
            AND b."trainingProgramId"=%s
            ORDER BY b.name, r."recordedAt" DESC LIMIT 500''', (program_id,)).fetchall()
    return {'items': [{k: item.get(k) for k in ('id', 'topic', 'aiTitle', 'recordedAt', 'durationMinutes', 'batchName', 'playerUrl')}
                      for item in items]}
