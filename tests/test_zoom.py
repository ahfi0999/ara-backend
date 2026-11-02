import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from fastapi import HTTPException
from app.main import app
from app.auth import authenticate, Principal
from app import zoom_security, zoom_webhook, zoom_api


def test_encrypted_tokens_round_trip_and_tamper():
    with patch.object(zoom_security, 'get_settings', return_value=SimpleNamespace(zoom_token_encryption_key='12' * 32)):
        encrypted = zoom_security.seal({'access_token': 'secret', 'refresh_token': 'rotating'})
        assert 'secret' not in encrypted
        assert zoom_security.unseal(encrypted)['refresh_token'] == 'rotating'
        parts = encrypted.split('.')
        parts[2] = ('A' if parts[2][0] != 'A' else 'B') + parts[2][1:]
        with pytest.raises(HTTPException):
            zoom_security.unseal('.'.join(parts))


def test_signature_rejects_modified_expired_and_invalid():
    raw, timestamp, secret = b'{"event":"meeting.ended"}', '1791630000', 'fixture'
    signature = 'v0=' + hmac.new(secret.encode(), b'v0:' + timestamp.encode() + b':' + raw, hashlib.sha256).hexdigest()
    assert zoom_security.verify_webhook(raw, timestamp, signature, secret, int(timestamp))
    assert not zoom_security.verify_webhook(raw + b' ', timestamp, signature, secret, int(timestamp))
    assert not zoom_security.verify_webhook(raw, timestamp, signature, secret, int(timestamp) + 301)
    assert not zoom_security.verify_webhook(raw, timestamp, 'v0=oops', secret, int(timestamp))


def test_event_drops_tokens_urls_and_pii_and_is_order_independent():
    event = {'event': 'recording.completed', 'event_ts': 1791630000000, 'payload': {'account_id': 'account', 'object': {
        'id': 123456789, 'uuid': 'instance', 'host_id': 'host', 'topic': 'private',
        'recording_files': [{'id': 'b', 'download_url': 'secret'}, {'id': 'a', 'file_type': 'MP4'}]}}}
    value = zoom_webhook.normalize_event(event)
    event['payload']['object']['recording_files'].reverse()
    assert zoom_webhook.normalize_event(event) == value
    assert 'secret' not in json.dumps(value) and 'private' not in json.dumps(value)
    assert value['meetingId'] == '123456789'


def test_signed_webhook_challenge_and_rejected_signature():
    raw = json.dumps({'event': 'endpoint.url_validation', 'payload': {'plainToken': 'challenge'}}).encode()
    timestamp = str(int(time.time()))
    signature = 'v0=' + hmac.new(b'fixture', b'v0:' + timestamp.encode() + b':' + raw, hashlib.sha256).hexdigest()
    with patch.object(zoom_webhook, 'get_settings', return_value=SimpleNamespace(zoom_webhook_secret_token='fixture')), TestClient(app) as client:
        assert client.post('/api/lms/zoom/webhook', content=raw).status_code == 401
        response = client.post('/api/lms/zoom/webhook', content=raw, headers={'x-zm-request-timestamp': timestamp, 'x-zm-signature': signature})
        assert response.status_code == 200
        assert response.json()['encryptedToken'] == hmac.new(b'fixture', b'challenge', hashlib.sha256).hexdigest()


def test_meeting_response_never_exposes_host_start_url_or_password():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    try:
        with patch.object(zoom_api, 'zoom_get', return_value={'topic': 'Class', 'type': 2, 'start_url': 'privileged', 'password': 'secret'}), TestClient(app) as client:
            response = client.get('/api/lms/zoom/meeting?accountId=account&meetingId=123456789')
            assert response.json() == {'topic': 'Class', 'type': 2}
        app.dependency_overrides[authenticate] = lambda: Principal(subject='learner', permissions=frozenset(['read:my-training-programs']))
        with TestClient(app) as client:
            assert client.post('/api/lms/zoom/connect').status_code == 403
    finally:
        app.dependency_overrides.clear()


class _Result:
    def __init__(self, value):
        self.value = value

    def first(self):
        return self.value

    def scalar(self):
        return self.value

    def mappings(self):
        return self


def _fake_session(used_by_class):
    calls = []

    class Session:
        def execute(self, statement, params=None):
            sql = str(statement)
            calls.append(sql)
            if 'FOR UPDATE' in sql:
                return _Result({'id': 'a1'})
            if 'FROM "ZoomSession"' in sql:
                return _Result({'used': 1} if used_by_class else None)
            if 'to_regclass' in sql:
                return _Result(True)
            if 'FROM "ClassRecording"' in sql:
                return _Result(None)
            return _Result(('a1',))

    from contextlib import contextmanager

    @contextmanager
    def uow():
        yield Session()
    return uow, calls


@pytest.mark.parametrize('used, expected', [(False, 'DELETE FROM "ZoomAccount"'), (True, "status='REMOVED'")])
def test_remove_account_deletes_unused_and_hides_used(used, expected):
    uow, calls = _fake_session(used)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    try:
        with patch.object(zoom_api, 'unit_of_work', uow), TestClient(app) as client:
            response = client.patch('/api/lms/zoom/accounts', json={'id': 'a1', 'action': 'remove'})
        assert response.status_code == 200
        assert any(expected in sql for sql in calls)
    finally:
        app.dependency_overrides.clear()


def test_pause_account_erases_keys():
    uow, calls = _fake_session(False)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    try:
        with patch.object(zoom_api, 'unit_of_work', uow), TestClient(app) as client:
            assert client.patch('/api/lms/zoom/accounts', json={'id': 'a1', 'action': 'deactivate'}).status_code == 200
            assert client.patch('/api/lms/zoom/accounts', json={'id': 'a1', 'action': 'wipe'}).status_code == 422
        assert any("status='INACTIVE',credentials=NULL" in sql for sql in calls)
    finally:
        app.dependency_overrides.clear()
