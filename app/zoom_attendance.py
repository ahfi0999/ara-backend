"""Who attended a Zoom class, read from Zoom's own meeting reports.

Pick a connected Zoom account and a date: `classes` lists what was held that day, and `report`
shows who joined one of them, when, and for how long. Zoom keeps these reports only on paid
plans, and the account's app needs Zoom's report scopes. Nothing is stored here; the attendance
trainers mark by hand lives in batch_workflow.py.
"""
import io
import re
import threading
import time
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import quote
from xml.sax.saxutils import escape
import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from .auth import Principal, require_permission
from .orm import unit_of_work
from .zoom_client import account_token

router = APIRouter(prefix='/api/lms/zoom-attendance', tags=['Zoom attendance'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]

IST = timezone(timedelta(hours=5, minutes=30))
WORKERS = 6
# Below this share of the class, a person is flagged as having left early or joined late.
LOW_SHARE = 75


class StrictBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class DayRequest(StrictBody):
    accountId: str = Field(min_length=1, max_length=200)
    date: date


class ClassRequest(DayRequest):
    meetingId: str = Field(pattern=r'^\d{8,13}$')


# ---------------------------------------------------------------- Zoom calls

def zoom_error(response: httpx.Response) -> HTTPException:
    """A message an admin can act on, from Zoom's error reply."""
    try:
        message = str(response.json().get('message') or '')
    except Exception:
        message = ''
    if response.status_code == 401:
        return HTTPException(409, 'Zoom rejected access. Reconnect this account under Setup → Zoom Accounts')
    missing = re.search(r'does not contain scopes:\s*\[([^\]]*)\]', message)
    if missing:
        return HTTPException(400, "This Zoom account's app is missing a permission Zoom needs for attendance "
            f'({missing.group(1).strip()}). Add it on the app\'s Scopes page in the Zoom App Marketplace, then try again')
    if 'paid' in message.lower():
        return HTTPException(400, 'Zoom keeps attendance reports only on paid plans, and this Zoom account is on the free plan')
    if response.status_code == 404:
        return HTTPException(404, 'Zoom has no report for this class')
    if response.status_code == 429:
        return HTTPException(503, 'Zoom is busy right now. Try again in a minute')
    return HTTPException(502, 'Zoom could not return the attendance report. Try again')


class Zoom:
    def __init__(self, token: str):
        self.client = httpx.Client(base_url='https://api.zoom.us/v2', headers={'Authorization': 'Bearer ' + token},
            timeout=15, follow_redirects=False)

    def get(self, path: str, **params):
        for attempt in range(3):
            try:
                response = self.client.get(path, params=params)
            except httpx.HTTPError:
                raise HTTPException(503, 'Zoom could not be reached. Try again') from None
            if response.status_code == 429 and attempt < 2:
                time.sleep(1 + attempt)
                continue
            if response.status_code >= 400:
                raise zoom_error(response)
            return response.json()

    def pages(self, path: str, key: str, **params):
        found, token = [], ''
        for _ in range(50):
            data = self.get(path, page_size=300, next_page_token=token, **params)
            found += data.get(key) or []
            token = data.get('next_page_token') or ''
            if not token:
                return found
        return found


def meeting_path(uuid: str) -> str:
    # Zoom asks for a double-encoded UUID when it starts with '/' or contains '//'.
    encoded = quote(uuid, safe='')
    if uuid.startswith('/') or '//' in uuid:
        encoded = quote(encoded, safe='')
    return f'/report/meetings/{encoded}/participants'


# Participant reports of finished classes never change, so a warm server reuses them.
_cache: dict[str, tuple[float, list]] = {}
_cache_lock = threading.Lock()


def remember(key: str, seconds: int, load):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = load()
    with _cache_lock:
        if len(_cache) >= 500:
            for old in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
                _cache.pop(old, None)
        _cache[key] = (now + seconds, value)
    return value


def zoom_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)
    except ValueError:
        return None


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def hosts(zoom: Zoom) -> list[str]:
    try:
        return [user['id'] for user in zoom.pages('/users', 'users', status='active') if user.get('id')]
    except HTTPException as error:
        if error.status_code != 400 or 'missing a permission' not in str(error.detail):
            raise
        return ['me']  # Without the list-users scope, read the account owner's classes.


def sessions_on(account_id: str, zoom: Zoom, day: date) -> list[dict]:
    """Every Zoom session that started on this India date. A class can have several when the host reconnects."""
    def load():
        # Zoom reads these dates in UTC, so look one day either side and keep the India date.
        start, end = day - timedelta(days=1), min(day + timedelta(days=1), datetime.now(timezone.utc).date())
        users = hosts(zoom)
        with ThreadPoolExecutor(WORKERS) as pool:
            lists = pool.map(lambda user: zoom.pages(f'/report/users/{user}/meetings', 'meetings',
                type='past', **{'from': start.isoformat(), 'to': end.isoformat()}), users)
        found = {}
        for meeting in (item for items in lists for item in items):
            began = zoom_time(meeting.get('start_time'))
            if began and meeting.get('uuid') and began.astimezone(IST).date() == day:
                found[meeting['uuid']] = meeting
        return sorted(found.values(), key=lambda m: m['start_time'])
    today = datetime.now(IST).date()
    return remember(f'sessions:{account_id}:{day}', 120 if day >= today - timedelta(days=1) else 900, load)


def participants(account_id: str, zoom: Zoom, session: dict) -> list:
    def load():
        try:
            return zoom.pages(meeting_path(session['uuid']), 'participants')
        except HTTPException as error:
            if error.status_code == 404:
                return []  # Zoom keeps no report for a session nobody joined.
            raise
    ended = zoom_time(session.get('end_time'))
    settled = ended and ended < datetime.now(timezone.utc) - timedelta(hours=1)
    return remember(f'people:{account_id}:{session["uuid"]}', 86400 if settled else 60, load)


def connect(account_id: str) -> Zoom:
    return Zoom(account_token(account_id))


# ---------------------------------------------------------------- shaping

def normal_name(value: str) -> str:
    return ' '.join(re.sub(r"[^\w\s']", ' ', value.lower()).split())


def covered_minutes(spans: list[tuple[datetime, datetime]]) -> int:
    """Minutes inside the class, counting overlapping joins (two devices) once."""
    total, current = 0.0, None
    for start, end in sorted(spans):
        if current and start <= current[1]:
            current = (current[0], max(current[1], end))
            continue
        if current:
            total += (current[1] - current[0]).total_seconds()
        current = (start, end)
    if current:
        total += (current[1] - current[0]).total_seconds()
    return round(total / 60)


def group_classes(sessions: list[dict]) -> list[dict]:
    """One row per meeting held that day; reconnects of the same meeting are one class."""
    classes = {}
    for session in sessions:
        meeting_id = str(session.get('id') or '')
        if not meeting_id:
            continue
        began, ended = zoom_time(session.get('start_time')), zoom_time(session.get('end_time'))
        item = classes.setdefault(meeting_id, {'meetingId': meeting_id, 'topic': session.get('topic') or 'Zoom meeting',
            'host': session.get('user_name') or session.get('user_email') or '', 'start': began, 'end': ended or began,
            'sessions': 0, 'uuids': []})
        item['topic'] = session.get('topic') or item['topic']
        item['start'] = min(item['start'], began)
        item['end'] = max(item['end'], ended or began)
        item['sessions'] += 1
        item['uuids'].append(session['uuid'])
    for item in classes.values():
        item['minutes'] = max(1, round((item['end'] - item['start']).total_seconds() / 60))
    return sorted(classes.values(), key=lambda c: c['start'])


def attendance(sessions: list[dict], records: list[list]) -> list[dict]:
    """Who joined, merging each person's rejoins. The host (trainer's Zoom user) is left out."""
    host_emails = {(s.get('user_email') or '').lower() for s in sessions} - {''}
    host_names = {normal_name(s.get('user_name') or '') for s in sessions} - {''}
    rows = []
    for session, people in zip(sessions, records):
        for p in people:
            if p.get('status') == 'in_waiting_room':
                continue
            name, email = (p.get('name') or '').strip(), (p.get('user_email') or '').strip().lower()
            if email in host_emails or (normal_name(name) in host_names and not email):
                continue
            joined = zoom_time(p.get('join_time')) or zoom_time(session.get('start_time'))
            left = zoom_time(p.get('leave_time')) or joined + timedelta(seconds=int(p.get('duration') or 0))
            if joined:
                rows.append((name, email, joined, max(left, joined)))
    # Someone who joins once with their email and once without it is the same person.
    names_by_email = {}
    for name, email, *_ in rows:
        if email and normal_name(name):
            names_by_email.setdefault(normal_name(name), set()).add(email)
    people = {}
    for name, email, joined, left in rows:
        if not email:
            matches = names_by_email.get(normal_name(name), set())
            key = next(iter(matches)) if len(matches) == 1 else 'name:' + (normal_name(name) or 'unknown')
        else:
            key = email
        item = people.setdefault(key, {'key': key, 'names': Counter(), 'email': key if '@' in key else '', 'spans': []})
        if name:
            item['names'][name] += 1
        item['spans'].append((joined, left))
    result = []
    for item in people.values():
        spans = sorted(item['spans'])
        result.append({'key': item['key'], 'name': item['names'].most_common(1)[0][0] if item['names'] else item['email'] or 'Unknown',
            'email': item['email'], 'joins': len(spans), 'firstJoin': iso(spans[0][0]), 'lastLeave': iso(max(end for _, end in spans)),
            'minutes': covered_minutes(spans), 'spans': [[iso(a), iso(b)] for a, b in spans]})
    return sorted(result, key=lambda p: (-p['minutes'], p['name'].lower()))


def recordings(account_id: str, day: date) -> dict[str, dict]:
    """Recordings of that day's classes, if they were saved to the LMS."""
    with unit_of_work() as session:
        if not session.execute(text('''SELECT to_regclass('"ClassRecording"') IS NOT NULL''')).scalar():
            return {}
        rows = session.execute(text('''SELECT "meetingId",status,"playerUrl" FROM "ClassRecording"
            WHERE "zoomAccountId"=:account AND NOT hidden
              AND ("recordedAt" + interval '330 minutes')::date = :day ORDER BY "recordedAt"'''),
            {'account': account_id, 'day': day}).mappings()
        found = {}
        for row in rows:
            found.setdefault(row['meetingId'], {'status': row['status'], 'playerUrl': row['playerUrl'] if row['status'] == 'READY' else None})
        return found


def check_day(day: date) -> None:
    if day > datetime.now(IST).date():
        raise HTTPException(400, 'Pick today or an earlier date')


# ---------------------------------------------------------------- endpoints

@router.get('/accounts')
def accounts(principal: Admin):
    with unit_of_work() as session:
        rows = session.execute(text('''SELECT id,label,status FROM "ZoomAccount" WHERE status<>'REMOVED'
            ORDER BY status<>'CONNECTED', label''')).mappings()
        return {'accounts': [dict(row) for row in rows]}


@router.post('/classes')
def classes(body: DayRequest, principal: Admin):
    check_day(body.date)
    zoom = connect(body.accountId)
    held = group_classes(sessions_on(body.accountId, zoom, body.date))
    saved = recordings(body.accountId, body.date)
    return {'date': body.date.isoformat(), 'classes': [
        {'meetingId': c['meetingId'], 'topic': c['topic'], 'host': c['host'], 'start': iso(c['start']), 'end': iso(c['end']),
         'minutes': c['minutes'], 'sessions': c['sessions'], 'recording': saved.get(c['meetingId'])} for c in held]}


def class_report(body: ClassRequest) -> dict:
    check_day(body.date)
    zoom = connect(body.accountId)
    sessions = [s for s in sessions_on(body.accountId, zoom, body.date) if str(s.get('id')) == body.meetingId]
    if not sessions:
        raise HTTPException(404, 'This class was not held on that date')
    with ThreadPoolExecutor(WORKERS) as pool:
        records = list(pool.map(lambda s: participants(body.accountId, zoom, s), sessions))
    held = group_classes(sessions)[0]
    span = held['minutes']
    people = attendance(sessions, records)
    for person in people:
        person['share'] = min(100, round(100 * person['minutes'] / span))
    return {'date': body.date.isoformat(), 'meetingId': body.meetingId, 'topic': held['topic'], 'host': held['host'],
        'start': iso(held['start']), 'end': iso(held['end']), 'minutes': span, 'sessions': held['sessions'],
        'recording': recordings(body.accountId, body.date).get(body.meetingId), 'people': people}


@router.post('/report')
def report(body: ClassRequest, principal: Admin):
    return class_report(body)


# ---------------------------------------------------------------- Excel

def column(index: int) -> str:
    name = ''
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def clean(value) -> str:
    return escape(re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(value)))


STYLES = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="5"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="14"/><name val="Calibri"/></font>
<font><i/><sz val="11"/><color rgb="FF555555"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="6"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FF1B2A8F"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFD9F2E3"/></patternFill></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFFBE3E4"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFFFF1D6"/></patternFill></fill></fills>
<borders count="2"><border/><border><left style="thin"><color rgb="FFC9CFE6"/></left><right style="thin"><color rgb="FFC9CFE6"/></right>
<top style="thin"><color rgb="FFC9CFE6"/></top><bottom style="thin"><color rgb="FFC9CFE6"/></bottom></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="8"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>
<xf numFmtId="0" fontId="3" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="4" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
<xf numFmtId="0" fontId="0" fillId="4" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
TITLE, NOTE, HEAD, NAME, CELL, GOOD, LOW = 1, 2, 3, 4, 5, 6, 7


def sheet(rows: list[tuple[int, list[tuple[object, int]]]], widths: list[int], freeze_row: int) -> str:
    cols = ''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, 1))
    body = []
    for number, cells in rows:
        out = []
        for index, (value, style) in enumerate(cells, 1):
            ref = f'{column(index)}{number}'
            if value is None:
                out.append(f'<c r="{ref}" s="{style}"/>')
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                out.append(f'<c r="{ref}" s="{style}"><v>{value}</v></c>')
            else:
                out.append(f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{clean(value)}</t></is></c>')
        body.append(f'<row r="{number}">{"".join(out)}</row>')
    pane = (f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{freeze_row}" topLeftCell="A{freeze_row + 1}" '
            'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'{pane}<cols>{cols}</cols><sheetData>{"".join(body)}</sheetData></worksheet>')


def workbook(sheets: list[tuple[str, str]]) -> bytes:
    """A plain .xlsx built with the standard library; Excel, Google Sheets and Numbers open it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as z:
        overrides = ''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(sheets) + 1))
        z.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            f'{overrides}</Types>')
        z.writestr('_rels/.rels', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>')
        names = ''.join(f'<sheet name="{clean(name[:31])}" sheetId="{i}" r:id="rId{i}"/>' for i, (name, _) in enumerate(sheets, 1))
        z.writestr('xl/workbook.xml', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>{names}</sheets></workbook>')
        links = ''.join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1))
        z.writestr('xl/_rels/workbook.xml.rels', '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{links}<Relationship Id="rId{len(sheets) + 1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr('xl/styles.xml', STYLES)
        for i, (_, xml) in enumerate(sheets, 1):
            z.writestr(f'xl/worksheets/sheet{i}.xml', xml)
    return buffer.getvalue()


def clock(value: str) -> str:
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(IST).strftime('%I:%M %p').lstrip('0')


def report_workbook(data: dict) -> bytes:
    day = date.fromisoformat(data['date'])
    title = f"{data['topic']} — {day:%d %b %Y} ({clock(data['start'])} to {clock(data['end'])} IST, {data['minutes']} min)"
    rows = [(1, [(title, TITLE)]),
            (2, [(f"{len(data['people'])} people joined. Time in class counts rejoins once; "
                  f'under {LOW_SHARE}% of the class is marked red.', NOTE)]),
            (4, [(h, HEAD) for h in ('Name', 'Email', 'First joined', 'Last left', 'Minutes in class', '% of class', 'Times joined')])]
    for number, p in enumerate(data['people'], 5):
        rows.append((number, [(p['name'], NAME), (p['email'], CELL), (clock(p['firstJoin']), CELL), (clock(p['lastLeave']), CELL),
            (p['minutes'], CELL), (f"{p['share']}%", GOOD if p['share'] >= LOW_SHARE else LOW), (p['joins'], CELL)]))
    times = [(1, [('Every time each person entered and left (IST). Several lines mean they dropped out and joined again.', NOTE)]),
             (3, [(h, HEAD) for h in ('Name', 'Joined', 'Left', 'Minutes')])]
    number = 4
    for p in data['people']:
        for start, end in p['spans']:
            minutes = round((zoom_time(end) - zoom_time(start)).total_seconds() / 60)
            times.append((number, [(p['name'], NAME), (clock(start), CELL), (clock(end), CELL), (minutes, CELL)]))
            number += 1
    return workbook([('Attendance', sheet(rows, [30, 32, 14, 14, 16, 12, 14], 4)),
                     ('Join and leave times', sheet(times, [30, 14, 14, 12], 3))])


@router.post('/export')
def export(body: ClassRequest, principal: Admin):
    data = class_report(body)
    safe = re.sub(r'[^A-Za-z0-9]+', '-', data['topic']).strip('-')[:60] or 'class'
    return Response(report_workbook(data), media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename="attendance-{safe}-{body.date.isoformat()}.xlsx"'})
