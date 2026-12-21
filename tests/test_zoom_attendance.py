import io
import zipfile
from datetime import date, datetime, timezone
from xml.dom.minidom import parseString
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import zoom_attendance as m
from app.auth import Principal, authenticate

ADMIN = Principal(subject='test-admin', permissions={'admin:dashboards'})
BASE = '/api/lms/zoom-attendance'
DAY = date(2026, 12, 18)


def session(uuid, start, end, minutes, meeting_id=97697255995, topic='ServiceNow 8pm'):
    return {'uuid': uuid, 'id': meeting_id, 'topic': topic, 'start_time': start, 'end_time': end, 'duration': minutes,
            'user_name': 'Fiona Solutions', 'user_email': 'host@fiona.example'}


def person(name, start, end, email='', status='in_meeting'):
    return {'name': name, 'user_email': email, 'join_time': start, 'leave_time': end, 'status': status}


def test_admin_permission_required():
    app = FastAPI(); app.include_router(m.router)
    client = TestClient(app)
    assert client.get(BASE + '/accounts').status_code == 401
    app.dependency_overrides[authenticate] = lambda: Principal(subject='student', permissions={'read:my-training'})
    body = {'accountId': 'a', 'date': '2026-12-18', 'meetingId': '97697255995'}
    assert client.get(BASE + '/accounts').status_code == 403
    for path in ('/classes', '/report', '/export'):
        assert client.post(BASE + path, json=body).status_code == 403


def test_zoom_errors_say_what_to_fix():
    def error(status, message):
        return m.zoom_error(httpx.Response(status, json={'code': 1, 'message': message}))
    scope = error(400, 'Invalid access token, does not contain scopes:[report:read:list_meeting_participants:admin].')
    assert scope.status_code == 400 and 'report:read:list_meeting_participants:admin' in scope.detail
    paid = error(400, 'Only available for Paid or ZMP account: abc')
    assert paid.status_code == 400 and 'paid plans' in paid.detail
    assert error(401, 'Invalid access token').status_code == 409
    assert error(404, 'Meeting does not exist').status_code == 404
    assert error(500, 'boom').status_code == 502


def test_meeting_uuid_is_double_encoded_only_when_zoom_asks():
    assert m.meeting_path('abc+12==') == '/report/meetings/abc%2B12%3D%3D/participants'
    assert m.meeting_path('/abc//x=') == '/report/meetings/%252Fabc%252F%252Fx%253D/participants'


def test_minutes_count_overlapping_joins_once():
    t = lambda minute: datetime(2026, 12, 18, 14, minute, tzinfo=timezone.utc)
    assert m.covered_minutes([(t(0), t(30)), (t(20), t(40)), (t(50), t(55))]) == 45


def test_classes_on_a_day_keep_the_india_date_and_merge_reconnects():
    class FakeZoom:
        def pages(self, path, key, **params):
            if path == '/users':
                return [{'id': 'u1'}]
            return [session('a', '2026-12-18T14:30:00Z', '2026-12-18T15:20:00Z', 50),
                    session('b', '2026-12-18T15:22:00Z', '2026-12-18T16:10:00Z', 48),
                    # 19 Dec 00:30 IST is the next day in India though it is 18 Dec in UTC.
                    session('c', '2026-12-18T19:00:00Z', '2026-12-18T20:00:00Z', 60, meeting_id=111222333, topic='Late'),
                    # 17 Dec 23:00 IST belongs to the day before.
                    session('d', '2026-12-17T17:30:00Z', '2026-12-17T18:00:00Z', 30, meeting_id=444555666, topic='Early')]
    sessions = m.sessions_on('test-account-ist', FakeZoom(), DAY)
    assert [s['uuid'] for s in sessions] == ['a', 'b']
    [held] = m.group_classes(sessions)
    assert (held['meetingId'], held['sessions'], held['minutes']) == ('97697255995', 2, 100)
    assert m.iso(held['start']) == '2026-12-18T14:30:00Z' and m.iso(held['end']) == '2026-12-18T16:10:00Z'


def test_attendance_merges_rejoins_and_leaves_out_host_and_waiting_room():
    sessions = [session('a', '2026-12-18T14:30:00Z', '2026-12-18T15:20:00Z', 50),
                session('b', '2026-12-18T15:22:00Z', '2026-12-18T16:10:00Z', 48)]
    records = [
        [person('Fiona Solutions', '2026-12-18T14:30:00Z', '2026-12-18T15:20:00Z'),
         person('Asha K', '2026-12-18T14:31:00Z', '2026-12-18T15:20:00Z', email='Asha@Example.com'),
         person('Ravi', '2026-12-18T14:40:00Z', '2026-12-18T15:00:00Z'),
         person('Guest', '2026-12-18T14:35:00Z', '2026-12-18T14:36:00Z', status='in_waiting_room')],
        [person('asha k', '2026-12-18T15:22:00Z', '2026-12-18T16:10:00Z'),
         person('Ravi', '2026-12-18T15:30:00Z', '2026-12-18T15:40:00Z')],
    ]
    people = m.attendance(sessions, records)
    assert [(p['name'], p['email'], p['joins'], p['minutes']) for p in people] == [
        ('Asha K', 'asha@example.com', 2, 97), ('Ravi', '', 2, 30)]
    assert people[0]['firstJoin'] == '2026-12-18T14:31:00Z' and people[0]['lastLeave'] == '2026-12-18T16:10:00Z'


def test_report_and_excel(monkeypatch):
    sessions = [session('a', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z', 100)]
    monkeypatch.setattr(m, 'connect', lambda account: object())
    monkeypatch.setattr(m, 'sessions_on', lambda account, zoom, day: sessions)
    monkeypatch.setattr(m, 'participants', lambda account, zoom, s: [
        person('Asha <K> & co', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z'),
        person('Ravi', '2026-12-18T14:30:00Z', '2026-12-18T15:00:00Z')])
    monkeypatch.setattr(m, 'recordings', lambda account, day: {'97697255995': {'status': 'READY', 'playerUrl': 'https://player.example/1'}})
    monkeypatch.setattr(m, 'check_day', lambda day: None)
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    client = TestClient(app)
    body = {'accountId': 'acc', 'date': '2026-12-18', 'meetingId': '97697255995'}

    listed = client.post(BASE + '/classes', json={'accountId': 'acc', 'date': '2026-12-18'}).json()
    assert listed['classes'][0]['recording']['status'] == 'READY' and listed['classes'][0]['minutes'] == 100

    report = client.post(BASE + '/report', json=body).json()
    assert report['minutes'] == 100 and [(p['name'], p['share']) for p in report['people']] == [('Asha <K> & co', 100), ('Ravi', 30)]
    assert client.post(BASE + '/report', json={**body, 'meetingId': '123123123'}).status_code == 404

    response = client.post(BASE + '/export', json=body)
    assert response.headers['content-type'].startswith('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    assert 'attendance-ServiceNow-8pm-2026-12-18.xlsx' in response.headers['content-disposition']
    book = zipfile.ZipFile(io.BytesIO(response.content))
    for name in book.namelist():
        parseString(book.read(name))  # every part is well-formed XML
    sheet = book.read('xl/worksheets/sheet1.xml').decode()
    assert 'Asha &lt;K&gt; &amp; co' in sheet and '30%' in sheet


def test_future_dates_are_refused():
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    response = TestClient(app).post(BASE + '/classes', json={'accountId': 'acc', 'date': '2999-01-01'})
    assert response.status_code == 400 and response.json()['detail'] == 'Pick today or an earlier date'
