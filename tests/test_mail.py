from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import mailbox, mail_api
from app.mail_transport import html_body


@pytest.fixture
def client():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset(['admin:dashboards']))
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


RAW = b'From: Fixture <from@example.test>\r\nTo: Recipient <to@example.test>\r\nSubject: Fixture\r\nDate: Sat, 10 Oct 2026 12:00:00 +0000\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nFixture body'


def test_message_shape_and_flags():
    row = mailbox.summary(RAW, b'1 (UID 41 FLAGS (\\Seen \\Flagged))', 'INBOX', detail=True)
    assert row['uid'] == 41 and row['read'] and row['starred']
    assert row['fromEmail'] == 'from@example.test' and row['body'] == 'Fixture body'


def test_out_of_range_mail_page_does_not_repeat_first_message(client):
    imap = MagicMock()
    @contextmanager
    def opened(*args, **kwargs):
        yield imap, 1
    with patch.object(mailbox, 'account_for', return_value=SimpleNamespace(id=1)), patch.object(mailbox, 'mailbox', opened):
        response = client.get('/api/lms/emails/list?page=2')
        assert response.status_code == 200 and response.json()['emails'] == []
        imap.fetch.assert_not_called()


def test_trash_uses_single_uid_and_never_expunge(client):
    imap = MagicMock(capabilities=(b'IMAP4rev1', b'MOVE'))
    imap.uid.return_value = ('OK', [])
    @contextmanager
    def opened(*args, **kwargs):
        yield imap, 5
    with patch.object(mailbox, 'account_for'), patch.object(mailbox, 'mailbox', opened):
        assert client.delete('/api/lms/emails/41').status_code == 200
        imap.uid.assert_called_once_with('MOVE', '41', '"[Gmail]/Trash"')
        imap.expunge.assert_not_called()


def test_mail_uses_authenticated_admin_and_validates_headers(client):
    with patch.object(mail_api, 'deliver') as send:
        response = client.post('/api/lms/emails/send', json={'to': 'to@example.test', 'subject': 'hello\r\nBcc: other@example.test', 'body': 'Fixture'})
        assert response.status_code == 422
        send.assert_not_called()
        app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee', permissions=frozenset(['read:my-training']))
        assert client.post('/api/lms/emails/send', json={'to': 'to@example.test', 'subject': 'Fixture', 'body': 'Fixture'}).status_code == 403
        assert client.get('/api/lms/emails/list').status_code == 403
        send.assert_not_called()


def test_plain_text_email_is_escaped():
    assert '&lt;script&gt;' in html_body('<script>\nFixture')
    assert '<br/>' in html_body('<script>\nFixture')
