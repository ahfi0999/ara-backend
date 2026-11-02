"""Class recordings: file choice, Vimeo fallback, and who may see recordings."""
from fastapi.testclient import TestClient
from fastapi import HTTPException
import pytest
from app.main import app
from app.auth import authenticate, Principal
from app import class_recordings as m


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
