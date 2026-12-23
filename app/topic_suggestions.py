"""Suggested topic names for a class video, from what was said in the class.

The words come from the video's Vimeo captions (the VTT file Vimeo makes by itself). For a recording
copied from Zoom that has none yet, Zoom's audio transcript of the same class is used instead. The AI
(Admin -> Setup -> AI) suggests names; nothing is filled in until an editor picks one. The transcript
is read when needed and never stored: only a short suggested name is kept on each recording, so the
"Add link" picker can show what each class was about.
"""
import json
import logging
import re
from collections import OrderedDict
from threading import Lock
from time import monotonic
from typing import Annotated
from urllib.parse import quote
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from .ai_provider import ai_config, complete
from .auth import Principal, authenticate
from .database import lms_connection
from .zoom_client import Reauthorize, account_token, zoom_get_with_token

log = logging.getLogger(__name__)
router = APIRouter(prefix='/api/lms', tags=['Topic suggestions'])

VIMEO_ID = re.compile(r'vimeo\.com/(?:video/|(?:[\w-]+/)*)(\d{6,12})(?=[/?#]|$)', re.I)
TIMING = re.compile(r'^(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3}\s+-->')
EXCERPT_WORDS = 3500  # enough to name a class; small enough for any provider's free tier
MIN_WORDS = 40  # fewer words than this is a silent or very short video
SYSTEM = ('You name lessons in an online training course from what the trainer said in the class. '
          'Reply with JSON only, like {"titles": ["...", "...", "..."]}.')


# ---------------------------------------------------------------- reading the class

def vimeo_id(link: str) -> str | None:
    """The video number in a Vimeo link (player.vimeo.com/video/<id>, vimeo.com/<id>/<hash>, ...)."""
    match = VIMEO_ID.search(link or '')
    return match[1] if match else None


def vtt_words(vtt: str, speakers: bool = False) -> str:
    """The spoken words in a VTT caption file, without numbers, times or tags. Zoom puts the
    speaker's name before each line; names are not needed to name a topic, so they are dropped."""
    words = []
    for line in vtt.splitlines():
        line = line.strip()
        if not line or line.startswith(('WEBVTT', 'NOTE', 'STYLE', 'REGION')) or line.isdigit() or TIMING.match(line):
            continue
        line = re.sub(r'<[^>]*>', '', line).strip()
        if speakers:
            line = re.sub(r'^[^:]{1,60}:\s+', '', line)
        if line and (not words or words[-1] != line):
            words.append(line)
    return ' '.join(words)


def excerpt(text: str, words: int = EXCERPT_WORDS, parts: int = 7) -> str:
    """A long class, cut down to evenly spread parts from start to end."""
    all_words = text.split()
    if len(all_words) <= words:
        return ' '.join(all_words)
    size = words // parts
    step = (len(all_words) - size) / (parts - 1)
    return ' … '.join(' '.join(all_words[round(i * step):round(i * step) + size]) for i in range(parts))


def vimeo_transcript(video: str) -> str:
    from .class_recordings import vimeo
    try:
        tracks = vimeo('GET', f'/videos/{video}/texttracks').get('data', [])
    except HTTPException:
        return ''  # not a video in our Vimeo account, or Vimeo is not connected
    tracks = [t for t in tracks if isinstance(t, dict) and t.get('link')]
    # Captions someone uploaded beat Vimeo's automatic ones; English first.
    tracks.sort(key=lambda t: (not t.get('active'), 'autogen' in (t.get('language') or ''),
                               not (t.get('language') or '').startswith('en')))
    for track in tracks[:2]:
        try:
            response = httpx.get(track['link'], timeout=20, follow_redirects=True)
        except httpx.HTTPError:
            continue
        text = vtt_words(response.text) if response.status_code == 200 else ''
        if len(text.split()) >= MIN_WORDS:
            return text
    return ''


_lists: dict = {}  # Zoom account -> (expires, meetings, token): the account-wide list, briefly kept


def recording_files(account_id: str, uuid: str) -> tuple[list[dict], str]:
    """The files Zoom keeps for one recorded meeting, and a token to download them. Read from the
    meeting itself when the Zoom app may, else from the account's recording list (what the sync uses)."""
    from .class_recordings import list_recordings
    try:
        token = account_token(account_id)
    except (HTTPException, Reauthorize):
        return [], ''
    path = quote(quote(uuid, safe=''), safe='') if uuid.startswith('/') or '//' in uuid else quote(uuid, safe='')
    try:
        return zoom_get_with_token(f'/meetings/{path}/recordings', token).get('recording_files', []), token
    except (HTTPException, Reauthorize):
        pass  # this Zoom app can only list recordings account-wide
    with _lock:
        cached = _lists.get(account_id)
    if cached and cached[0] > monotonic():
        meetings, token = cached[1], cached[2]
    else:
        try:
            meetings, token = list_recordings(account_id)
        except (HTTPException, Reauthorize):
            return [], ''
        with _lock:
            _lists[account_id] = (monotonic() + 600, meetings, token)
    meeting = next((m for m in meetings if m.get('uuid') == uuid), None)
    return (meeting or {}).get('recording_files', []), token


def zoom_transcript(video: str) -> str:
    """Zoom's audio transcript of the class this Vimeo video was copied from."""
    from .class_recordings import table_ready
    with lms_connection() as db:
        if not table_ready(db):
            return ''
        row = db.execute('''SELECT "zoomAccountId","meetingUuid" FROM "ClassRecording" WHERE "vimeoUri"=%s
            AND "zoomAccountId" IS NOT NULL LIMIT 1''', (f'/videos/{video}',)).fetchone()
    if not row:
        return ''
    files, token = recording_files(row['zoomAccountId'], row['meetingUuid'])
    for file in files:
        if file.get('file_type') == 'TRANSCRIPT' and file.get('download_url') and file.get('status') in (None, 'completed'):
            sep = '&' if '?' in file['download_url'] else '?'
            try:  # the same way the sync downloads the class video
                response = httpx.get(f"{file['download_url']}{sep}access_token={token}", timeout=20, follow_redirects=True)
            except httpx.HTTPError:
                return ''
            text = vtt_words(response.text, speakers=True) if response.status_code == 200 else ''
            return text if len(text.split()) >= MIN_WORDS else ''
    return ''


_words: OrderedDict = OrderedDict()  # video -> (expires, words, source); a few recent videos only
_lock = Lock()


def transcript(video: str) -> tuple[str, str]:
    """What was said in the video, and where it came from ('vimeo' or 'zoom'); empty if neither has it."""
    with _lock:
        cached = _words.get(video)
        if cached and cached[0] > monotonic():
            return cached[1], cached[2]
    words, source = vimeo_transcript(video), 'vimeo'
    if not words:
        words, source = zoom_transcript(video), 'zoom'
    if words:
        with _lock:
            _words[video] = (monotonic() + 1800, words, source)
            _words.move_to_end(video)
            while len(_words) > 20:
                _words.popitem(last=False)
    return words, source if words else ''


# ---------------------------------------------------------------- asking the AI

def parse_titles(reply: str) -> list[str]:
    """Up to three clean, different names from the AI's answer (JSON, or a plain list as a fallback)."""
    found = None
    match = re.search(r'\{.*\}', reply, re.S)
    if match:
        try:
            data = json.loads(match[0])
            found = data.get('titles') if isinstance(data, dict) else None
        except ValueError:
            found = None
    if not isinstance(found, list):
        found = [re.sub(r'^\s*(?:[-*•]|\d+[.)])\s*', '', line) for line in reply.splitlines()
                 if line.strip() and not line.strip().endswith(':') and '{' not in line and '}' not in line]
    titles: list[str] = []
    for title in found:
        if not isinstance(title, str):
            continue
        title = ' '.join(title.strip().strip('"\'“”‘’`*').split()).rstrip('.')[:120]
        if title and len(title.split()) <= 14 and title.lower() not in {t.lower() for t in titles}:
            titles.append(title)
    return titles[:3]


def ask_titles(words: str, course: str = '', module: str = '', earlier: list[str] | tuple = (),
               timeout: float = 40) -> list[str]:
    parts = []
    if course:
        parts.append(f'Course: {course}')
    if module:
        parts.append(f'Module: {module}')
    if earlier:
        parts.append('Topic names already in this module, in order:\n' + '\n'.join(f'- {t}' for t in earlier[-15:]))
    parts.append('Words spoken in this class (automatic captions, so some words may be wrong; parts of a long '
                 'class are joined with "…"):\n"""\n' + excerpt(words) + '\n"""')
    parts.append('Suggest 3 different topic names for this class, each at most 8 words, saying what was taught. '
                 'Match the style of the topic names already in the module, if there are any. Do not use dates, '
                 'trainer or student names, greetings, or words like "class", "session" or "recording". '
                 'Reply with JSON only: {"titles": ["first", "second", "third"]}')
    return parse_titles(complete(SYSTEM, '\n\n'.join(parts), max_tokens=300, timeout=timeout))


# ---------------------------------------------------------------- endpoint

Name = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class SuggestInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    trainingProgramId: int = Field(gt=0)
    link: str = Field(min_length=10, max_length=500)
    module: str = Field(default='', max_length=200)
    topics: list[Name] = Field(default_factory=list, max_length=200)


_usage: OrderedDict = OrderedDict()
_answers: OrderedDict = OrderedDict()  # (video, course, module, earlier) -> (expires, titles, source)


def reserve(subject: str, limit: int = 40, window: int = 600):
    """Each editor can ask for suggestions a fair number of times in ten minutes."""
    now = monotonic()
    with _lock:
        for key in [k for k, (expires, _) in _usage.items() if expires <= now]:
            del _usage[key]
        expires, count = _usage.get(subject, (now + window, 0))
        if count >= limit:
            raise HTTPException(429, 'Too many name suggestions for now. Try again in a few minutes.',
                                headers={'Retry-After': str(max(1, int(expires - now)))})
        _usage[subject] = (expires, count + 1)
        while len(_usage) > 300:
            _usage.popitem(last=False)


@router.post('/topic-suggestions')
def suggest(body: SuggestInput, principal: Annotated[Principal, Depends(authenticate)]):
    """Suggested names for a lesson whose link is a Vimeo video. Asked for by the course editor
    when a link is added; the editor decides whether to use one."""
    from .trainer_scope import course_editor
    with lms_connection() as db:
        course_editor(db, principal, body.trainingProgramId)
        course = db.execute('SELECT title FROM "TrainingProgram" WHERE id=%s', (body.trainingProgramId,)).fetchone()
    if not course:
        raise HTTPException(404, 'Course not found')
    video = vimeo_id(body.link)
    if not video:
        return {'titles': [], 'reason': 'not-vimeo'}
    if not ai_config():
        return {'titles': [], 'reason': 'not-set-up'}
    earlier = tuple(t for t in body.topics if t)[-15:]
    key = (video, course['title'] or '', body.module, earlier)
    with _lock:
        cached = _answers.get(key)
    if cached and cached[0] > monotonic():
        return {'titles': cached[1], 'source': cached[2]}
    reserve(principal.subject)
    words, source = transcript(video)
    if not words:
        return {'titles': [], 'reason': 'no-transcript'}
    titles = ask_titles(words, course['title'] or '', body.module, earlier)
    if not titles:
        return {'titles': [], 'reason': 'no-answer'}
    with _lock:
        _answers[key] = (monotonic() + 3600, titles, source)
        while len(_answers) > 200:
            _answers.popitem(last=False)
    return {'titles': titles, 'source': source}


# ---------------------------------------------------------------- names for the picker

_columns_ready = False


def names_ready(db) -> bool:
    """Whether the recordings table has the suggested-name columns (20261222_recording_ai_title.sql)."""
    global _columns_ready
    if not _columns_ready:
        _columns_ready = bool(db.execute('''SELECT 1 FROM information_schema.columns
            WHERE table_name='ClassRecording' AND column_name='aiTitleTriedAt' ''').fetchone())
    return _columns_ready


def name_recordings(deadline: float, limit: int = 2) -> int:
    """Give a few ready recordings a suggested name, newest first. Runs inside the recording check,
    so it stops in time (deadline, a monotonic() time) and does only a few each run. A recording
    with no captions yet is tried again later; after three days it is left unnamed."""
    from .class_recordings import table_ready
    if not ai_config():
        return 0
    with lms_connection() as db:
        if not table_ready(db) or not names_ready(db):
            return 0
        rows = db.execute('''SELECT id,"vimeoUri" FROM "ClassRecording" WHERE status='READY' AND "vimeoUri" IS NOT NULL
            AND "aiTitle" IS NULL AND ("aiTitleTriedAt" IS NULL OR "aiTitleTriedAt" < now() - interval '3 hours')
            ORDER BY "recordedAt" DESC LIMIT %s''', (limit,)).fetchall()
    named = 0
    for row in rows:
        if monotonic() > deadline:
            break
        title = None
        words, _ = transcript(row['vimeoUri'].rsplit('/', 1)[-1])
        if words:
            try:
                titles = ask_titles(words, timeout=20)
            except HTTPException as error:
                log.warning('Naming recordings stopped: %s', error.detail)
                break  # provider down or out of credit: leave the rest for a later run
            title = titles[0] if titles else None
        with lms_connection() as db:
            if title:
                db.execute('UPDATE "ClassRecording" SET "aiTitle"=%s,"aiTitleTriedAt"=now() WHERE id=%s', (title, row['id']))
                named += 1
            else:
                db.execute('''UPDATE "ClassRecording" SET "aiTitleTriedAt"=now(),
                    "aiTitle"=CASE WHEN "recordedAt" < now() - interval '3 days' THEN '' ELSE NULL END WHERE id=%s''',
                    (row['id'],))
    return named
