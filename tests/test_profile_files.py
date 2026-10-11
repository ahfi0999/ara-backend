from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import profile, file_access


@pytest.fixture
def client():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='auth0|learner', permissions=frozenset(['read:my-training']))
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def test_profile_targets_verified_subject(client):
    with patch.object(profile, 'management_get', return_value={'picture': 'https://example.test/old.png'}), \
         patch.object(profile, 'management_patch') as update:
        response = client.put('/api/lms/me/profile', data={'name': 'Learner', 'email': 'learner@example.test', 'userId': 'other-user'})
        assert response.status_code == 204
        assert update.call_args.args == ('users/auth0%7Clearner', {'name': 'Learner', 'email': 'learner@example.test'})


def test_failed_profile_update_preserves_old_avatar(client):
    with patch.object(profile, 'management_get', return_value={'picture': 'https://example.test/old.png'}), \
         patch.object(profile, 'upload_picture', return_value='https://example.test/new.png'), \
         patch.object(profile, 'management_patch', side_effect=HTTPException(409, 'Already exists')), \
         patch.object(profile, 'remove_stored_files') as cleanup:
        response = client.put('/api/lms/me/profile', data={'name': 'Learner', 'email': 'learner@example.test'}, files={'picture': ('p.png', b'x', 'image/png')})
        assert response.status_code == 409
        cleanup.assert_called_once_with(['https://example.test/new.png'])


def test_foreign_storage_host_never_signed(client):
    with patch.object(file_access, 'managed_key', return_value=None), patch.object(file_access, 's3_client') as storage:
        assert client.get('/api/lms/utils/get-file-access-url', params={'fileUrl': 'https://other.test/private/secret'}).status_code == 400
        storage.assert_not_called()


def test_denied_file_never_signed(client):
    with patch.object(file_access, 'managed_key', return_value='private/fixture'), \
         patch.object(file_access, 'lms_connection'), \
         patch.object(file_access, 'allowed_file', return_value=False), patch.object(file_access, 's3_client') as storage:
        assert client.get('/api/lms/utils/get-file-access-url', params={'fileUrl': 'https://example.test/file'}).status_code == 403
        storage.assert_not_called()


def test_upload_permission_required(client):
    with patch.object(file_access, 'upload_file') as storage:
        assert client.post('/api/lms/utils/upload-blob', files={'attachment': ('x.txt', b'x', 'text/plain')}).status_code == 403
        storage.assert_not_called()
