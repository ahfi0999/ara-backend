from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch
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
    imap.status.return_value = ('OK', [b'"INBOX" (UNSEEN 0)'])
    @contextmanager
    def opened(*args, **kwargs):
        yield imap, 1
    with patch.object(mailbox, 'account_for', return_value=SimpleNamespace(id=1)), patch.object(mailbox, 'mailbox', opened):
        response = client.get('/api/lms/emails/list?page=2')
        assert response.status_code == 200 and response.json()['emails'] == []
        imap.fetch.assert_not_called()


def test_trash_uses_single_uid_and_never_expunge(client):
    imap = MagicMock(capabilities=('IMAP4REV1', 'MOVE'))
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


def test_list_reports_real_unread_count_and_searches_whole_mailbox(client):
    imap = MagicMock(capabilities=('IMAP4REV1', 'X-GM-EXT-1'))
    imap.status.return_value = ('OK', [b'"INBOX" (UNSEEN 69)'])
    imap.uid.side_effect = lambda *args: ('OK', [b'3 7 12']) if args[0] == 'SEARCH' else (
        'OK', [(b'1 (UID 12 FLAGS (\\Seen))', RAW), b')', (b'2 (UID 7 FLAGS ())', RAW), b')'])
    @contextmanager
    def opened(*args, **kwargs):
        yield imap, 87
    with patch.object(mailbox, 'account_for', return_value=SimpleNamespace(id=1)), patch.object(mailbox, 'mailbox', opened):
        body = client.get('/api/lms/emails/list?q=' + 'résumé refund').json()
    assert body['unread'] == 69 and body['total'] == 3
    assert [row['uid'] for row in body['emails']] == [12, 7]
    search = imap.uid.call_args_list[0].args
    assert search == ('SEARCH', 'CHARSET', 'UTF-8', 'X-GM-RAW')
    assert imap.literal == 'résumé refund'.encode('utf-8')
    fetch = imap.uid.call_args_list[1].args
    assert fetch[0] == 'FETCH' and fetch[1] == '12,7,3'


def test_preload_peeks_without_marking_read_and_skips_large_messages(client):
    imap = MagicMock()
    # One FETCH: message 5 arrives whole; message 6 is larger than the limit, so it arrives cut off.
    imap.uid.return_value = ('OK', [
        (b'1 (UID 5 RFC822.SIZE 4000 BODY[]<0> {%d}' % len(RAW), RAW), b' FLAGS ())',
        (b'2 (UID 6 RFC822.SIZE 9000000 FLAGS (\\Seen) BODY[]<0> {%d}' % len(RAW), RAW), b')',
    ])
    @contextmanager
    def opened(*args, **kwargs):
        yield imap, 6
    with patch.object(mailbox, 'account_for'), patch.object(mailbox, 'mailbox', opened):
        body = client.get('/api/lms/emails/preload?uids=5,6').json()
    assert [row['uid'] for row in body['emails']] == [5]
    assert body['emails'][0]['read'] is False and body['emails'][0]['body'] == 'Fixture body'
    assert body['emails'][0]['size'] == 4000
    assert imap.uid.call_args_list == [call('FETCH', '5,6', f'(UID FLAGS RFC822.SIZE BODY.PEEK[]<0.{mailbox.PRELOAD_MESSAGE_BYTES}>)')]
    assert client.get('/api/lms/emails/preload?uids=1,2,3,4,5,6,7,8,9,10,11').status_code == 422


def test_connections_are_reused_and_dropped_ones_replaced(monkeypatch):
    made = []
    class Fake:
        def __init__(self, *args, **kwargs):
            self.capabilities, self.dead = ('IMAP4REV1',), False
            made.append(self)
        def login(self, *args):
            return 'OK', [b'ok']
        def capability(self):
            return 'OK', [b'IMAP4rev1 MOVE']
        def select(self, *args, **kwargs):
            if self.dead:
                raise mailbox.imaplib.IMAP4.abort('socket error: EOF')
            return 'OK', [b'4']
        def logout(self):
            return 'BYE', []
    monkeypatch.setattr(mailbox.imaplib, 'IMAP4_SSL', Fake)
    mailbox._pool.clear()
    account = SimpleNamespace(id=9, imapHost='imap.example.test', imapPort=993, email='a@example.test', appPassword='x')
    with mailbox.mailbox(account, 'INBOX') as (first, count):
        assert count == 4 and 'MOVE' in first.capabilities
    with mailbox.mailbox(account, 'INBOX') as (second, _):
        assert second is first and len(made) == 1
    first.dead = True
    with mailbox.mailbox(account, 'INBOX') as (third, _):
        assert third is not first and len(made) == 2
    account.appPassword = 'changed'
    with mailbox.mailbox(account, 'INBOX') as (fourth, _):
        assert fourth is not third and len(made) == 3
    mailbox._pool.clear()


def test_idle_connections_age_on_the_wall_clock_and_reuse_checks_quickly(monkeypatch):
    clock = [1000.0]
    timeouts = []
    class Fake:
        def __init__(self, *args, **kwargs):
            self.capabilities = ('IMAP4REV1',)
            self.sock = SimpleNamespace(settimeout=timeouts.append)
        def login(self, *args):
            return 'OK', [b'ok']
        def capability(self):
            return 'OK', [b'IMAP4rev1']
        def select(self, *args, **kwargs):
            return 'OK', [b'1']
        def logout(self):
            return 'BYE', []
    monkeypatch.setattr(mailbox.imaplib, 'IMAP4_SSL', Fake)
    monkeypatch.setattr(mailbox.time, 'time', lambda: clock[0])
    mailbox._pool.clear()
    account = SimpleNamespace(id=9, imapHost='imap.example.test', imapPort=993, email='a@example.test', appPassword='x')
    with mailbox.mailbox(account, 'INBOX') as (first, _):
        pass
    clock[0] += 60
    with mailbox.mailbox(account, 'INBOX') as (second, _):
        assert second is first
    assert timeouts == [mailbox.PROBE_TIMEOUT, mailbox.IO_TIMEOUT]
    # Paused longer than the limit (as a Lambda server can be): sign in afresh.
    clock[0] += mailbox.IDLE_LIMIT + 1
    with mailbox.mailbox(account, 'INBOX') as (third, _):
        assert third is not first
    mailbox._pool.clear()
