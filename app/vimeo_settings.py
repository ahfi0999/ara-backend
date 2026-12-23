"""Admin -> Setup -> Vimeo: connect or change the Vimeo account used for class recordings.

The access token is stored sealed in "IntegrationCredential" (provider 'vimeo'), together
with the domains allowed to embed the videos. Until that table exists, the token and domains
from the backend settings file are used, so nothing breaks.
"""
from typing import Annotated
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .config import get_settings
from .database import lms_connection
from .zoom_security import seal, unseal

router = APIRouter(prefix='/api/lms/vimeo', tags=['Vimeo'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]
REQUIRED = {'private', 'create', 'edit', 'interact', 'upload', 'video_files'}
API = 'https://api.vimeo.com'
HEADERS = {'Accept': 'application/vnd.vimeo.*+json;version=3.4'}


def _stored() -> dict | None:
    try:
        with lms_connection() as db:
            if not db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n']:
                return None
            row = db.execute('SELECT credentials,settings FROM "IntegrationCredential" WHERE provider=%s',
                             ('vimeo',)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    secret = unseal(row['credentials'])
    settings = row['settings'] or {}
    return {'token': secret.get('token', ''), 'domains': settings.get('domains', []),
            'maxVideos': settings.get('maxVideos')}


def video_limit() -> int:
    """How many videos this environment may keep in Vimeo; 0 means no limit.

    Production leaves it unset. Dev keeps "maxVideos" in its own Vimeo settings row (or sets
    VIMEO_MAX_VIDEOS), so testing never fills the Vimeo account production uses.
    """
    stored = (_stored() or {}).get('maxVideos')
    for value in (stored, get_settings().vimeo_max_videos):
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 0


def vimeo_config() -> tuple[str, list[str]]:
    """The Vimeo token and embed domains: Admin setup first, else the backend settings file."""
    stored = _stored()
    if stored and stored['token']:
        return stored['token'], stored['domains']
    settings = get_settings()
    return settings.vimeo_access_token.strip(), [d.strip() for d in settings.vimeo_embed_domains.split(',') if d.strip()]


def _check(token: str) -> dict:
    """Verify a token with Vimeo and describe the account it belongs to."""
    headers = {**HEADERS, 'Authorization': 'bearer ' + token}
    try:
        verify = httpx.get(API + '/oauth/verify', headers=headers, timeout=20)
        if verify.status_code in (401, 403):
            raise HTTPException(400, 'Vimeo rejected this token')
        verify.raise_for_status()
        me = httpx.get(API + '/me?fields=name,link,account,upload_quota.space', headers=headers, timeout=20).json()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, 'Vimeo could not be reached') from None
    scopes = set((verify.json().get('scope') or '').split())
    space = (me.get('upload_quota') or {}).get('space') or {}
    return {'account': me.get('name'), 'link': me.get('link'), 'plan': me.get('account'),
            'scopes': sorted(scopes), 'missingScopes': sorted(REQUIRED - scopes),
            'freeBytes': space.get('free'), 'maxBytes': space.get('max')}


@router.get('')
def status(principal: Admin):
    token, domains = vimeo_config()
    source = 'admin' if (_stored() or {}).get('token') else ('settings file' if token else None)
    with lms_connection() as db:
        editable = bool(db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n'])
    if not token:
        return {'connected': False, 'editable': editable, 'domains': domains}
    try:
        info = _check(token)
    except HTTPException as error:
        return {'connected': False, 'editable': editable, 'domains': domains, 'error': error.detail, 'source': source}
    return {'connected': True, 'editable': editable, 'source': source, 'domains': domains,
            'maxVideos': video_limit(),
            'folderLayout': _root_prefix() + '<Zoom account> / <meeting topic> · <meeting ID>', **info}


def _root_prefix() -> str:
    root = get_settings().vimeo_root_folder.strip()
    return f'{root} / ' if root else ''


class VimeoInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    token: str | None = Field(default=None, min_length=20, max_length=200, repr=False)
    domains: list[str] | None = Field(default=None, max_length=20)


def _save(principal: Principal, token: str, domains: list[str]):
    with lms_connection() as db:
        if not db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n']:
            raise HTTPException(409, 'Vimeo settings storage has not been enabled for this environment')
        db.execute('''INSERT INTO "IntegrationCredential" (provider,credentials,settings,"updatedBy","updatedAt")
            VALUES ('vimeo',%s,jsonb_build_object('domains',%s::jsonb),%s,now())
            ON CONFLICT (provider) DO UPDATE SET credentials=EXCLUDED.credentials,
              settings=COALESCE("IntegrationCredential".settings,'{}'::jsonb) || EXCLUDED.settings,
              "updatedBy"=EXCLUDED."updatedBy","updatedAt"=now()''',
            (seal({'token': token}), __import__('json').dumps(domains), principal.subject))


def _clean_domains(values: list[str]) -> list[str]:
    out = []
    for value in values:
        host = value.strip().lower().removeprefix('https://').removeprefix('http://').split('/')[0]
        if host and all(part.replace('-', '').isalnum() for part in host.split('.')) and host not in out:
            out.append(host)
    return out


@router.put('')
def connect(body: VimeoInput, principal: Admin):
    """Connect (or switch) the Vimeo account, and/or change the embed domains."""
    token, domains = vimeo_config()
    if body.token:
        info = _check(body.token)
        if info['missingScopes']:
            raise HTTPException(400, 'This token is missing Vimeo permissions: ' + ', '.join(info['missingScopes']))
        token = body.token
    if not token:
        raise HTTPException(400, 'Enter a Vimeo access token')
    if body.domains is not None:
        domains = _clean_domains(body.domains)
        if not domains:
            raise HTTPException(400, 'Add at least one domain, e.g. lms.yourcompany.com')
    _save(principal, token, domains)
    return {'message': 'Vimeo settings saved'}


@router.get('/library')
def library(principal: Admin):
    """What is in Vimeo: totals, the account/meeting folders, the latest videos and the sync status."""
    from .class_recordings import LAST_SYNC, table_ready
    minutes = get_settings().recording_sync_minutes
    out = {'available': False, 'totals': {}, 'folders': [], 'recent': [],
           'sync': {'everyMinutes': minutes, 'last': LAST_SYNC or None}}
    with lms_connection() as db:
        if not table_ready(db):
            return out
        out['available'] = True
        totals = db.execute('''SELECT
              count(*) FILTER (WHERE status='READY') AS ready,
              count(*) FILTER (WHERE status IN ('UPLOADING','PROCESSING')) AS copying,
              count(*) FILTER (WHERE status='WAITING') AS waiting,
              count(*) FILTER (WHERE status='IGNORED') AS ignored,
              count(*) FILTER (WHERE status='FAILED' AND error IS DISTINCT FROM 'Deleted in Vimeo') AS failed,
              count(*) FILTER (WHERE status='FAILED' AND error='Deleted in Vimeo') AS deleted,
              coalesce(sum("durationMinutes") FILTER (WHERE status='READY'),0) AS minutes,
              count(DISTINCT "trainingBatchId") FILTER (WHERE status='READY') AS batches
            FROM "ClassRecording"''').fetchone()
        rows = db.execute('''SELECT a.label AS account, r."meetingId", max(r.topic) AS topic,
              count(*) FILTER (WHERE r."vimeoUri" IS NOT NULL) AS videos,
              coalesce(sum(r."durationMinutes") FILTER (WHERE r."vimeoUri" IS NOT NULL),0) AS minutes,
              max(r."recordedAt") AS "lastRecorded",
              bool_and(r.status='IGNORED') AS internal,
              array_remove(array_agg(DISTINCT b.name),NULL) AS batches
            FROM "ClassRecording" r JOIN "ZoomAccount" a ON a.id=r."zoomAccountId"
            LEFT JOIN "TrainingBatch" b ON b.id=r."trainingBatchId"
            WHERE r."vimeoUri" IS NOT NULL AND r.error IS DISTINCT FROM 'Deleted in Vimeo' AND r.status<>'DELETED'
            GROUP BY a.label, r."meetingId" ORDER BY a.label, max(r."recordedAt") DESC''').fetchall()
        recent = db.execute('''SELECT r.id,r.topic,r."recordedAt",r."durationMinutes",r.status,r.error,r."vimeoUri",r."playerUrl",
              b.name AS "batchName",a.label AS account
            FROM "ClassRecording" r LEFT JOIN "TrainingBatch" b ON b.id=r."trainingBatchId"
            LEFT JOIN "ZoomAccount" a ON a.id=r."zoomAccountId"
            WHERE r."vimeoUri" IS NOT NULL AND r.status NOT IN ('IGNORED','DELETED')
            ORDER BY r."recordedAt" DESC LIMIT 8''').fetchall()
    out['totals'] = dict(totals)
    accounts: dict[str, dict] = {}
    for row in rows:
        acc = accounts.setdefault(row['account'], {'account': row['account'], 'videos': 0, 'minutes': 0, 'meetings': []})
        acc['videos'] += row['videos']
        acc['minutes'] += row['minutes']
        acc['meetings'].append({'name': f"{row['topic']} · {row['meetingId']}", 'videos': row['videos'],
                                'minutes': row['minutes'], 'lastRecorded': row['lastRecorded'],
                                'batches': row['batches'], 'internal': row['internal']})
    out['folders'] = list(accounts.values())
    # Thumbnails from the account's video list (best effort; the page works without them).
    pictures = {}
    if vimeo_config()[0] and recent:
        try:
            from .class_recordings import vimeo_inventory
            pictures = vimeo_inventory()
        except Exception:
            pictures = {}
    out['recent'] = [{**{k: v for k, v in r.items() if k != 'vimeoUri'},
                      'thumbnail': (pictures.get(r['vimeoUri']) + '_640x360') if pictures.get(r['vimeoUri']) else None}
                     for r in recent]
    return out
