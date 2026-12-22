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


def session(uuid, start, end, minutes, meeting_id=97697255995, topic='ServiceNow 8pm', count=None):
    found = {'uuid': uuid, 'id': meeting_id, 'topic': topic, 'start_time': start, 'end_time': end, 'duration': minutes,
             'user_name': 'Fiona Solutions', 'user_email': 'host@fiona.example'}
    if count is not None:
        found['participants_count'] = count
    return found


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
    period = {'accountId': 'a', 'meetingId': '97697255995', 'start': '2026-12-01', 'end': '2026-12-18'}
    assert client.post(BASE + '/export-range', json=period).status_code == 403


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


def test_late_and_early_count_only_past_the_grace_time():
    [held] = m.group_classes([session('a', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z', 100)])
    people = [{'minutes': 100, 'firstJoin': '2026-12-18T14:40:00Z', 'lastLeave': '2026-12-18T16:00:00Z'},  # 10 min each: on time
              {'minutes': 60, 'firstJoin': '2026-12-18T14:55:00Z', 'lastLeave': '2026-12-18T15:40:00Z'},
              {'minutes': 100, 'firstJoin': '2026-12-18T14:20:00Z', 'lastLeave': '2026-12-18T16:20:00Z'}]  # waiting before start
    m.score(people, held)
    assert [(p['lateMinutes'], p['earlyMinutes']) for p in people] == [(10, 10), (25, 30), (0, 0)]
    assert [(m.came_late(p), m.left_early(p)) for p in people] == [(False, False), (True, True), (False, False)]


def test_report_and_excel_show_who_came_late_and_left_early(monkeypatch):
    sessions = [session('a', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z', 100)]
    monkeypatch.setattr(m, 'connect', lambda account: object())
    monkeypatch.setattr(m, 'sessions_on', lambda account, zoom, day: sessions)
    monkeypatch.setattr(m, 'participants', lambda account, zoom, s: [
        person('Asha', '2026-12-18T14:50:00Z', '2026-12-18T16:10:00Z'),
        person('Ravi', '2026-12-18T14:30:00Z', '2026-12-18T15:00:00Z')])
    monkeypatch.setattr(m, 'recordings', lambda account, day: {})
    monkeypatch.setattr(m, 'check_day', lambda day: None)
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    client = TestClient(app)
    body = {'accountId': 'acc', 'date': '2026-12-18', 'meetingId': '97697255995'}
    report = client.post(BASE + '/report', json=body).json()
    assert report['graceMinutes'] == 10
    assert {p['name']: (p['lateMinutes'], p['earlyMinutes']) for p in report['people']} == {'Asha': (20, 0), 'Ravi': (0, 70)}
    sheet = zipfile.ZipFile(io.BytesIO(client.post(BASE + '/export', json=body).content)).read('xl/worksheets/sheet1.xml').decode()
    assert '20 min late' in sheet and '70 min early' in sheet and '1 came late and 1 left early' in sheet


def test_period_lookups_stay_within_zooms_one_month_window():
    calls = []

    class FakeZoom:
        def pages(self, path, key, **params):
            if path == '/users':
                return [{'id': 'u1'}]
            calls.append((date.fromisoformat(params['from']), date.fromisoformat(params['to'])))
            return [session('in', '2026-10-31T14:30:00Z', '2026-10-31T16:00:00Z', 90),
                    # 1 Nov 00:30 IST is after the period in India.
                    session('after', '2026-10-31T19:00:00Z', '2026-10-31T20:00:00Z', 60)]
    found = m.sessions_between('test-account-range', FakeZoom(), date(2026, 10, 1), date(2026, 10, 31))
    assert [s['uuid'] for s in found] == ['in']
    calls.sort()
    assert calls[0][0] == date(2026, 9, 30) and calls[-1][1] == date(2026, 11, 1)
    assert all((b - a).days < 30 for a, b in calls)
    assert all((later[0] - earlier[1]).days == 1 for earlier, later in zip(calls, calls[1:]))


def test_period_download_builds_one_register_for_every_day_the_class_ran(monkeypatch):
    sessions = [session('d1', '2026-12-15T14:30:00Z', '2026-12-15T16:10:00Z', 100),
                session('d2', '2026-12-16T14:30:00Z', '2026-12-16T16:10:00Z', 100),
                session('other', '2026-12-16T10:00:00Z', '2026-12-16T11:00:00Z', 60, meeting_id=111222333, topic='Other')]
    people = {
        'd1': [person('Asha K', '2026-12-15T14:30:00Z', '2026-12-15T16:10:00Z', email='asha@example.com'),
               person('Ravi', '2026-12-15T14:50:00Z', '2026-12-15T15:30:00Z')],
        # Asha joins without her email the next day and is still one row; Ravi does not come.
        'd2': [person('Asha K', '2026-12-16T14:30:00Z', '2026-12-16T16:10:00Z')],
    }
    monkeypatch.setattr(m, 'connect', lambda account: object())
    monkeypatch.setattr(m, 'sessions_between', lambda account, zoom, first, last: sessions)
    monkeypatch.setattr(m, 'participants', lambda account, zoom, s: people[s['uuid']])
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    client = TestClient(app)
    body = {'accountId': 'acc', 'meetingId': '97697255995', 'start': '2026-12-01', 'end': '2026-12-20'}

    response = client.post(BASE + '/export-range', json=body)
    assert response.status_code == 200
    assert 'attendance-ServiceNow-8pm-2026-12-01-to-2026-12-20.xlsx' in response.headers['content-disposition']
    book = zipfile.ZipFile(io.BytesIO(response.content))
    for name in book.namelist():
        parseString(book.read(name))
    register = book.read('xl/worksheets/sheet1.xml').decode()
    assert '2 classes held, 2 people joined' in register
    assert 'Tue 15 Dec' in register and 'Wed 16 Dec' in register
    assert '2 of 2' in register and '1 of 2' in register and 'Absent' in register
    assert register.count('asha@example.com') == 1
    classes_sheet = book.read('xl/worksheets/sheet2.xml').decode()
    assert classes_sheet.count('Did not join') == 2  # the host was never in these test classes
    detail = book.read('xl/worksheets/sheet3.xml').decode()
    assert '20 min late' in detail and '40 min early' in detail

    assert client.post(BASE + '/export-range', json={**body, 'meetingId': '999888777'}).status_code == 404
    assert client.post(BASE + '/export-range', json={**body, 'start': '2026-12-21', 'end': '2026-12-20'}).status_code == 400
    too_long = client.post(BASE + '/export-range', json={**body, 'start': '2026-11-01', 'end': '2026-12-20'})
    assert too_long.status_code == 400 and '31 days' in too_long.json()['detail']
    assert client.post(BASE + '/export-range', json={**body, 'end': '2999-01-01'}).status_code == 400


def test_report_shows_when_the_trainer_host_was_there_or_that_they_never_joined(monkeypatch):
    sessions = [session('a', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z', 100)]
    joined = {'value': [person('Fiona Solutions', '2026-12-18T14:45:00Z', '2026-12-18T16:10:00Z', email='host@fiona.example'),
                        person('Asha', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z')]}
    monkeypatch.setattr(m, 'connect', lambda account: object())
    monkeypatch.setattr(m, 'sessions_on', lambda account, zoom, day: sessions)
    monkeypatch.setattr(m, 'participants', lambda account, zoom, s: joined['value'])
    monkeypatch.setattr(m, 'recordings', lambda account, day: {})
    monkeypatch.setattr(m, 'check_day', lambda day: None)
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    client = TestClient(app)
    body = {'accountId': 'acc', 'date': '2026-12-18', 'meetingId': '97697255995'}

    report = client.post(BASE + '/report', json=body).json()
    assert [p['name'] for p in report['people']] == ['Asha']  # the host is not counted as a learner
    host = report['hostPresence']
    assert (host['name'], host['lateMinutes'], host['earlyMinutes'], host['minutes']) == ('Fiona Solutions', 15, 0, 85)
    sheet = zipfile.ZipFile(io.BytesIO(client.post(BASE + '/export', json=body).content)).read('xl/worksheets/sheet1.xml').decode()
    assert 'Trainer (host) Fiona Solutions: joined 8:15 PM' in sheet and 'late by 15 min' in sheet

    joined['value'] = [person('Asha', '2026-12-18T14:30:00Z', '2026-12-18T16:10:00Z')]
    assert client.post(BASE + '/report', json=body).json()['hostPresence'] is None
    sheet = zipfile.ZipFile(io.BytesIO(client.post(BASE + '/export', json=body).content)).read('xl/worksheets/sheet1.xml').decode()
    assert 'Trainer (host) Fiona Solutions did not join this class.' in sheet


def test_someone_alone_in_the_link_before_or_after_class_does_not_move_its_times():
    # 9 Dec: one learner opened the link at 7:19 PM and sat alone for 3 minutes; the class ran 7:59 to 10:10.
    sessions = [session('early', '2026-12-09T13:49:00Z', '2026-12-09T13:52:00Z', 3, count=1),
                session('class', '2026-12-09T14:29:00Z', '2026-12-09T16:40:00Z', 131, count=14),
                session('after', '2026-12-09T16:45:00Z', '2026-12-09T16:46:00Z', 1, count=1)]
    [held] = m.group_classes(sessions)
    assert (m.iso(held['start']), m.iso(held['end']), held['minutes'], held['sessions']) == (
        '2026-12-09T14:29:00Z', '2026-12-09T16:40:00Z', 131, 3)
    records = [[person('Anita Yellapu', '2026-12-09T13:49:00Z', '2026-12-09T13:52:00Z')],
               [person('Fiona Solutions', '2026-12-09T14:29:00Z', '2026-12-09T16:40:00Z', email='host@fiona.example'),
                person('Anita Yellapu', '2026-12-09T14:32:00Z', '2026-12-09T16:40:00Z')], []]
    assert m.host_presence(sessions, records, held)['lateMinutes'] == 0
    [anita] = m.score(m.attendance(sessions, records), held)
    assert (anita['lateMinutes'], anita['earlyMinutes']) == (0, 0)
    # A day with nothing but stray joins still shows when they were.
    [stray] = m.group_classes(sessions[:1])
    assert m.iso(stray['start']) == '2026-12-09T13:49:00Z'


def test_different_names_are_never_guessed_to_be_one_person():
    # 21 Dec: "anita" (twice) and "Anita Yellapu" are listed as Zoom recorded them; the admin decides.
    sessions = [session('a', '2026-12-21T14:29:00Z', '2026-12-21T16:41:00Z', 132, count=14)]
    records = [[person('anita', '2026-12-21T14:32:00Z', '2026-12-21T15:08:00Z'),
                person('anita', '2026-12-21T15:08:00Z', '2026-12-21T15:40:00Z'),
                person('Anita Yellapu', '2026-12-21T15:40:00Z', '2026-12-21T16:41:00Z'),
                person('Nusrat\u2019s iPhone', '2026-12-21T14:35:00Z', '2026-12-21T15:00:00Z'),
                person('nusrat', '2026-12-21T15:00:00Z', '2026-12-21T16:41:00Z')]]
    people = {p['name']: p for p in m.attendance(sessions, records)}
    assert sorted(people) == ['Anita Yellapu', 'Nusrat\u2019s iPhone', 'anita', 'nusrat']
    assert (people['anita']['joins'], people['anita']['firstJoin']) == (2, '2026-12-21T14:32:00Z')
    rows = m.register([{'people': [people['anita']]}, {'people': [people['Anita Yellapu']]}])
    assert sorted(r['name'] for r in rows) == ['Anita Yellapu', 'anita']


def test_learners_are_late_or_early_against_the_trainer_not_whoever_came_in_first():
    # 15 Dec: a learner was in at 7:54 PM, the trainer came at 8:00 PM and left at 9:30 PM; one learner stayed on.
    sessions = [session('a', '2026-12-15T14:24:00Z', '2026-12-15T16:30:00Z', 126, count=5)]
    records = [[person('Fiona Solutions', '2026-12-15T14:30:00Z', '2026-12-15T16:00:00Z', email='host@fiona.example'),
                person('Early Bird', '2026-12-15T14:24:00Z', '2026-12-15T16:30:00Z'),
                person('nusrat', '2026-12-15T14:34:00Z', '2026-12-15T16:00:00Z'),
                person('Late Comer', '2026-12-15T14:41:00Z', '2026-12-15T16:00:00Z'),
                person('Went Early', '2026-12-15T14:30:00Z', '2026-12-15T15:49:00Z')]]
    [held] = m.group_classes(sessions)
    trainer = m.host_presence(sessions, records, held)
    assert (trainer['lateMinutes'], trainer['earlyMinutes']) == (6, 30)  # the trainer against the class itself
    people = {p['name']: p for p in m.score(m.attendance(sessions, records), held, trainer)}
    flags = {name: (m.came_late(p), m.left_early(p), p['lateMinutes'], p['earlyMinutes']) for name, p in people.items()}
    assert flags == {'Early Bird': (False, False, 0, 0), 'nusrat': (False, False, 4, 0),
                     'Late Comer': (True, False, 11, 0), 'Went Early': (False, True, 0, 11)}
    # A class the trainer never joined is measured from its own start and end.
    alone = {p['name']: p for p in m.score(m.attendance(sessions, records[:0] + [records[0][1:]]), held, None)}
    assert (alone['nusrat']['lateMinutes'], alone['nusrat']['earlyMinutes']) == (10, 30)
