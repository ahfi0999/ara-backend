from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import user_import, user_admin


@pytest.mark.parametrize('content', [b'name,email\n', b'name,email\nFixture,invalid\n',
    b'name,email\nOne,a@example.test\nTwo,a@example.test\n', b'password\nsecret\n'])
def test_invalid_csv_fails_before_provisioning(content):
    with pytest.raises(HTTPException) as error:
        user_import.parse_csv(content)
    assert error.value.status_code == 422


def test_csv_normalizes_and_accepts_utf8_bom():
    assert user_import.parse_csv(b'\xef\xbb\xbfname,email\nFixture,USER@example.test\n') == [
        {'name': 'Fixture', 'email': 'user@example.test'}]


def test_invitation_escapes_untrusted_name():
    assert '<script>' not in user_import.invitation('<script>', 'https://example.test/ticket')


def test_verification_uses_signed_identity_and_does_not_resend_when_verified():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='local|fixture', permissions=frozenset())
    try:
        with TestClient(app) as client, patch.object(user_admin, 'management_get', return_value={'email_verified': True}), \
             patch.object(user_admin, 'management_write') as write:
            response = client.put('/api/lms/users/send-email-verfication-link', json={'userId': 'other'})
            assert response.status_code == 400
            write.assert_not_called()
    finally:
        app.dependency_overrides.clear()
