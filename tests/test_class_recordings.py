"""Class recordings: file choice, Vimeo fallback, and who may see recordings."""
from fastapi.testclient import TestClient
from fastapi import HTTPException
import pytest
from app.main import app
from app.auth import authenticate, Principal
from app import class_recordings as m
from app import vimeo_settings
from app.vimeo_settings import video_limit as real_video_limit


@pytest.fixture(autouse=True)
def no_vimeo_limit(monkeypatch):
    """Like production: no limit on Vimeo copies, and no database read to find out."""
    monkeypatch.setattr(vimeo_settings, 'video_limit', lambda: 0)


def test_best_file_prefers_screen_with_speaker_and_waits_for_zoom():
    meeting = {'recording_files': [
        {'file_type': 'MP4', 'recording_type': 'gallery_view', 'download_url': 'g', 'status': 'completed'},
        {'file_type': 'M4A', 'recording_type': 'audio_only', 'download_url': 'a', 'status': 'completed'},
        {'file_type': 'MP4', 'recording_type': 'shared_screen_with_speaker_view', 'download_url': 's', 'status': 'completed'},
    ]}
    assert m.best_file(meeting)['download_url'] == 's'
    meeting['recording_files'][0]['status'] = 'processing'
    assert m.best_file(meeting) is None
    assert m.best_file({'recording_files': []}) is None


def test_vimeo_falls_back_to_unlisted_when_plan_cannot_hide(monkeypatch):
    calls = []
    def fake(method, path, json=None):
        calls.append((method, path, json))
        if json and json['privacy'].get('view') == 'disable':
            raise HTTPException(502, 'Vimeo: Upgrade to change privacy settings')
        return {'uri': '/videos/1', 'player_embed_url': 'https://player.vimeo.com/video/1'}
    monkeypatch.setattr(m, 'vimeo', fake)
    video = m.vimeo_pull('https://zoom.us/rec/download/x?access_token=t', 'Class')
    assert video['uri'] == '/videos/1'
    assert calls[-1][2]['privacy'] == {'view': 'unlisted'}
    assert all(c[2]['upload']['approach'] == 'pull' for c in calls if c[2])


def test_other_vimeo_errors_are_not_hidden(monkeypatch):
    monkeypatch.setattr(m, 'vimeo', lambda *a, **k: (_ for _ in ()).throw(HTTPException(502, 'Vimeo: quota exceeded')))
    with pytest.raises(HTTPException):
        m.vimeo_pull('https://zoom.us/x', 'Class')


def test_sync_needs_vimeo_before_claiming(monkeypatch):
    class Db:
        def execute(self, sql, params=()):
            self.sql = sql
            return self
        def fetchone(self):
            return {'n': '"ClassRecording"'}
        def fetchall(self):
            return [{'id': 'a1', 'label': 'Zoom'}]
    from contextlib import contextmanager
    @contextmanager
    def connection():
        yield Db()
    monkeypatch.setattr(m, 'lms_connection', connection)
    from app import vimeo_settings
    monkeypatch.setattr(vimeo_settings, 'vimeo_config', lambda: ('', []))
    with pytest.raises(HTTPException) as error:
        m.sync_recordings()
    assert error.value.status_code == 503


@pytest.mark.parametrize('path,method', [
    ('/api/lms/zoom/recordings', 'GET'), ('/api/lms/zoom/recordings/sync', 'POST'),
    ('/api/lms/trainer/recordings', 'GET')])
def test_learners_cannot_reach_admin_or_trainer_recordings(path, method):
    app.dependency_overrides[authenticate] = lambda: Principal(subject='t', permissions=frozenset(['read:my-training']))
    try:
        with TestClient(app) as client:
            assert client.request(method, path).status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_scheduled_sync_needs_the_scheduler_secret():
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import app
    from app import class_recordings
    client = TestClient(app)
    with patch.object(class_recordings, 'sync_recordings') as sync:
        with patch.object(class_recordings, 'get_settings', return_value=Settings(_env_file=None)):
            assert client.post('/api/lms/cron/recordings').status_code == 503
        with patch.object(class_recordings, 'get_settings', return_value=Settings(_env_file=None, cron_secret='fixture')):
            assert client.post('/api/lms/cron/recordings').status_code == 401
            assert client.post('/api/lms/cron/recordings', headers={'Authorization': 'Bearer wrong'}).status_code == 401
            sync.assert_not_called()
            sync.return_value = {'accounts': 1, 'found': 2, 'started': 1, 'ready': 0, 'failed': 0, 'errors': ['x']}
            response = client.get('/api/lms/cron/recordings', headers={'Authorization': 'Bearer fixture'})
            assert response.status_code == 200 and response.json()['started'] == 1 and response.json()['errors'] == 1
            sync.assert_called_once()


def _fake_db(rows_by_marker, log):
    """A tiny stand-in for lms_connection: each SQL statement is logged; results are picked by a marker."""
    from contextlib import contextmanager

    class Db:
        def execute(self, sql, params=()):
            log.append((' '.join(sql.split()), params))
            self.sql = sql
            return self

        def _rows(self):
            for marker, rows in rows_by_marker.items():
                if marker in self.sql:
                    return rows
            return []

        def fetchone(self):
            rows = self._rows()
            return rows[0] if rows else None

        def fetchall(self):
            return self._rows()

    @contextmanager
    def connection():
        yield Db()
    return connection


def test_sync_copies_recordings_without_a_batch(monkeypatch):
    log = []
    monkeypatch.setattr(m, 'lms_connection', _fake_db({
        'to_regclass': [{'n': '"ClassRecording"'}],
        'FROM "ZoomAccount"': [{'id': 'acc1', 'label': 'Fiona Solutions'}],
        'SET status=\'UPLOADING\'': [{'id': 'rec1'}],
    }, log))
    monkeypatch.setattr(m, 'vimeo_token', lambda: 'token')
    monkeypatch.setattr(m, 'match_session', lambda *a: None)  # not added as a class of any batch
    monkeypatch.setattr(m, 'match_by_code', lambda *a: None)
    meeting = {'uuid': 'u1', 'id': 123, 'topic': 'Weekly review', 'start_time': '2026-12-18T14:30:00Z',
               'duration': 84, 'recording_files': [
                   {'file_type': 'MP4', 'recording_type': 'speaker_view', 'download_url': 'https://zoom.us/d/1',
                    'status': 'completed'}]}
    monkeypatch.setattr(m, 'list_recordings', lambda account_id: ([meeting], 'zoom-token'))
    pulled, filed = [], []
    monkeypatch.setattr(m, 'vimeo_pull', lambda link, name: pulled.append(name) or {
        'uri': '/videos/9', 'player_embed_url': 'https://player.vimeo.com/video/9'})
    monkeypatch.setattr(m, 'file_video', lambda *a: filed.append(a))
    monkeypatch.setattr(m, 'reconcile_vimeo', lambda summary: None)
    summary = m.sync_recordings()
    assert summary['started'] == 1 and pulled == ['Weekly review · 18 Dec 2026']
    assert filed and filed[0][1] == 'Fiona Solutions'
    claim = next(sql for sql, _ in log if "SET status='UPLOADING'" in sql)
    assert 'trainingBatchId' not in claim  # a batch is no longer needed to copy
    assert "status IN ('WAITING','FAILED')" in claim  # "Not a class" (IGNORED) is never copied


def test_dev_stops_copying_at_its_vimeo_limit(monkeypatch):
    log = []
    monkeypatch.setattr(m, 'lms_connection', _fake_db({
        'to_regclass': [{'n': '"ClassRecording"'}],
        'FROM "ZoomAccount"': [{'id': 'acc1', 'label': 'Fiona Solutions'}],
        'SET status=\'UPLOADING\'': [],  # the database refuses the claim: the limit is reached
        'SELECT 1 FROM "ClassRecording"': [{'waiting': 1}],
    }, log))
    monkeypatch.setattr(vimeo_settings, 'video_limit', lambda: 2)
    monkeypatch.setattr(m, 'vimeo_token', lambda: 'token')
    monkeypatch.setattr(m, 'match_session', lambda *a: None)
    monkeypatch.setattr(m, 'match_by_code', lambda *a: None)
    meeting = {'uuid': 'u1', 'id': 123, 'topic': 'Class', 'start_time': '2026-12-18T14:30:00Z', 'duration': 60,
               'recording_files': [{'file_type': 'MP4', 'recording_type': 'speaker_view',
                                    'download_url': 'https://zoom.us/d/1', 'status': 'completed'}]}
    monkeypatch.setattr(m, 'list_recordings', lambda account_id: ([meeting], 'zoom-token'))
    pulled = []
    monkeypatch.setattr(m, 'vimeo_pull', lambda link, name: pulled.append(name))
    monkeypatch.setattr(m, 'reconcile_vimeo', lambda summary: None)
    summary = m.sync_recordings()
    assert pulled == [] and summary['started'] == 0 and summary['held'] == 1
    assert summary['errors'][0] == 'Not copied: this environment keeps at most 2 videos in Vimeo'
    claim, params = next((sql, p) for sql, p in log if "SET status='UPLOADING'" in sql)
    assert 'SELECT count(*) FROM "ClassRecording"' in claim and params == ('u1', 2, 2)


def test_video_limit_comes_from_dev_settings_and_production_has_none(monkeypatch):
    from app.config import Settings
    monkeypatch.setattr(vimeo_settings, 'get_settings', lambda: Settings(_env_file=None))
    monkeypatch.setattr(vimeo_settings, '_stored', lambda: {'token': 't', 'domains': [], 'maxVideos': None})
    assert real_video_limit() == 0  # production: no limit
    monkeypatch.setattr(vimeo_settings, '_stored', lambda: {'token': 't', 'domains': [], 'maxVideos': 2})
    assert real_video_limit() == 2
    monkeypatch.setattr(vimeo_settings, '_stored', lambda: None)
    monkeypatch.setattr(vimeo_settings, 'get_settings', lambda: Settings(_env_file=None, vimeo_max_videos=1))
    assert real_video_limit() == 1
    monkeypatch.setattr(vimeo_settings, '_stored', lambda: {'token': 't', 'domains': [], 'maxVideos': 'lots'})
    assert real_video_limit() == 1  # a broken value never removes the limit


def test_file_video_nests_account_folders_under_the_root_folder(monkeypatch):
    from app.config import Settings
    monkeypatch.setattr(m, 'get_settings', lambda: Settings(_env_file=None, vimeo_root_folder='LMS dev'))
    m._folders.clear()
    made = []

    def ensure(name, parent=None, match=None):
        made.append((name, parent))
        return f'/folders/{len(made)}'
    monkeypatch.setattr(m, 'ensure_folder', ensure)
    monkeypatch.setattr(m, 'vimeo', lambda *a, **k: {})
    path = m.file_video('/videos/5', 'Fiona Solutions', '123', 'ServiceNow')
    assert made[0] == ('LMS dev', None)
    assert made[1] == ('Fiona Solutions', '/folders/1')
    assert made[2][1] == '/folders/2'
    assert path == 'LMS dev / Fiona Solutions / ServiceNow · 123'
    monkeypatch.setattr(m, 'get_settings', lambda: Settings(_env_file=None))
    made.clear()
    m.file_video('/videos/5', 'Fiona Solutions', '123', 'ServiceNow')
    assert made[0] == ('Fiona Solutions', None)  # production: account folders stay at the top


def test_lesson_picker_gives_admins_every_account_and_trainers_their_batches(monkeypatch):
    from app import trainer_scope
    row = {'id': 'r1', 'topic': 'Class', 'recordedAt': '2026-12-18T14:30:00', 'durationMinutes': 84,
           'batchName': None, 'status': 'UPLOADING', 'zoomAccountId': 'acc1', 'zoomAccount': 'Fiona Solutions',
           'playerUrl': 'https://player.vimeo.com/video/9', 'error': None, 'hidden': False, 'batchId': None,
           'courseId': None, 'courseTitle': None}
    log = []
    monkeypatch.setattr(m, 'lms_connection', _fake_db({'to_regclass': [{'n': '"ClassRecording"'}],
                                                         'FROM "ClassRecording"': [row]}, log))
    principal = Principal(subject='a', permissions=frozenset(['admin:dashboards']))
    monkeypatch.setattr(trainer_scope, 'course_editor', lambda db, p, pid: 'admin')
    items = m.lesson_recordings(7, principal)['items']
    assert items[0]['zoomAccount'] == 'Fiona Solutions' and items[0]['status'] == 'UPLOADING'
    assert items[0]['playerUrl'] is None  # not playable until Vimeo has finished
    admin_sql = log[-1][0]
    assert "r.status NOT IN ('IGNORED','DELETED')" in admin_sql and 'b."trainingProgramId"=%s' not in admin_sql
    monkeypatch.setattr(trainer_scope, 'course_editor', lambda db, p, pid: 'trainer')
    m.lesson_recordings(7, principal)
    trainer_sql, params = log[-1]
    assert "r.status='READY'" in trainer_sql and 'b."trainingProgramId"=%s' in trainer_sql and params == (7,)


def _delete_setup(monkeypatch, row, vimeo_status=204):
    log, calls = [], []
    monkeypatch.setattr(m, 'lms_connection', _fake_db({'WHERE r.id=%s': [row]}, log))
    monkeypatch.setattr(m, 'vimeo_token', lambda: 'token')

    class Response:
        status_code = vimeo_status
    monkeypatch.setattr(m.httpx, 'delete', lambda url, **k: calls.append(url) or Response())
    return log, calls


def _row(**changes):
    return {'id': 'r1', 'status': 'READY', 'vimeoUri': '/videos/55', 'trainingBatchId': None, 'hidden': False,
            'usedIn': [], **changes}


ADMIN = Principal(subject='a', permissions=frozenset(['admin:dashboards']))


def test_delete_refuses_a_recording_a_lesson_uses(monkeypatch):
    log, calls = _delete_setup(monkeypatch, _row(usedIn=[
        {'courseId': 1, 'course': 'ServiceNow', 'module': 'Unit1', 'topic': 'Intro'}]))
    with pytest.raises(HTTPException) as error:
        m.admin_delete('r1', ADMIN)
    assert error.value.status_code == 409 and 'ServiceNow › Unit1 › Intro' in error.value.detail
    assert not calls and not any("status='DELETED'" in sql for sql, _ in log)


def test_delete_refuses_a_recording_its_batch_can_watch(monkeypatch):
    _, calls = _delete_setup(monkeypatch, _row(trainingBatchId=4))
    with pytest.raises(HTTPException) as error:
        m.admin_delete('r1', ADMIN)
    assert error.value.status_code == 409 and not calls


def test_delete_removes_the_vimeo_copy_and_keeps_the_row(monkeypatch):
    log, calls = _delete_setup(monkeypatch, _row())
    assert m.admin_delete('r1', ADMIN) == {'message': 'Recording deleted'}
    assert calls == [m.VIMEO + '/videos/55']
    assert any("status='DELETED'" in sql for sql, _ in log)  # kept, so the next check never copies it again


def test_delete_explains_a_token_without_the_delete_permission(monkeypatch):
    log, _ = _delete_setup(monkeypatch, _row(), vimeo_status=403)
    with pytest.raises(HTTPException) as error:
        m.admin_delete('r1', ADMIN)
    assert error.value.status_code == 403 and 'Delete' in error.value.detail
    assert not any("status='DELETED'" in sql for sql, _ in log)


def test_delete_treats_a_video_already_gone_from_vimeo_as_deleted(monkeypatch):
    log, _ = _delete_setup(monkeypatch, _row(), vimeo_status=404)
    m.admin_delete('r1', ADMIN)
    assert any("status='DELETED'" in sql for sql, _ in log)


def test_learners_cannot_delete_recordings():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='t', permissions=frozenset(['read:my-training']))
    try:
        with TestClient(app) as client:
            assert client.delete('/api/lms/zoom/recordings/r1').status_code == 403
    finally:
        app.dependency_overrides.clear()
