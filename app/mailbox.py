import base64
import hashlib
import imaplib
import re
import ssl
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
import time
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from .auth import require_permission
from .models import EmailAccount
from .orm import unit_of_work

router = APIRouter(prefix='/api/lms/emails', tags=['Mailbox'],
    dependencies=[Depends(require_permission('admin:dashboards'))])
FOLDERS = {'inbox': 'INBOX', 'sent': '[Gmail]/Sent Mail', 'drafts': '[Gmail]/Drafts',
    'trash': '[Gmail]/Trash', 'starred': '[Gmail]/Starred'}
Folder = Literal['inbox','sent','drafts','trash','starred']
PAGE_SIZE = 50
# Preloading is capped so one response stays far below the 6 MB Lambda limit.
# Larger messages are left out and load in full when opened.
PRELOAD_MAX = 10
PRELOAD_BYTES = 2_000_000
PRELOAD_MESSAGE_BYTES = 500_000
HEADERS = 'BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)]'

# Signing in to Gmail takes seconds, and every request used to sign in again.
# A few signed-in connections per account are kept and reused while they are fresh.
# Idle time is measured on the wall clock: on Lambda the server is paused between
# requests, and a paused server's monotonic clock may not count that time.
IDLE_LIMIT = 240
POOL_SIZE = 3
IO_TIMEOUT = 20
# A reused connection gets a short first answer time, so a silently dropped one is
# replaced quickly instead of waiting out the full timeout.
PROBE_TIMEOUT = 8
_pool: dict[tuple, list[tuple[imaplib.IMAP4_SSL, float]]] = {}
_pool_lock = threading.Lock()


def account_for(account_id):
    with unit_of_work() as db:
        account = db.scalar(select(EmailAccount).where(EmailAccount.id == account_id if account_id else EmailAccount.isDefault.is_(True)))
        if account is None:
            raise HTTPException(404, 'No email account configured')
        return account


def ok(result):
    status, data = result
    if status != 'OK':
        raise HTTPException(503, 'Mail server could not complete the request')
    return data


def _pool_key(account):
    # A changed app password gets a fresh sign-in instead of an old connection.
    secret = hashlib.sha256(str(account.appPassword or '').encode()).hexdigest()
    return (account.id, account.imapHost, int(account.imapPort), account.email, secret)


def _close(client):
    try:
        # Logout without CLOSE/EXPUNGE: never delete unrelated flagged mail.
        client.logout()
    except (OSError, imaplib.IMAP4.error):
        pass


def _sign_in(account):
    client = imaplib.IMAP4_SSL(account.imapHost, account.imapPort, ssl_context=ssl.create_default_context(), timeout=IO_TIMEOUT)
    try:
        ok(client.login(account.email, account.appPassword))
        # The greeting lists capabilities from before sign-in (Gmail adds MOVE only after it).
        client.capabilities = tuple(str(ok(client.capability())[-1], 'ascii', 'replace').upper().split())
    except BaseException:
        _close(client)
        raise
    return client


def _checkout(account):
    key, now, found, expired = _pool_key(account), time.time(), None, []
    with _pool_lock:
        for other, idle in _pool.items():
            fresh = [(client, used) for client, used in idle if now - used < IDLE_LIMIT]
            expired += [client for client, used in idle if now - used >= IDLE_LIMIT]
            if other == key and fresh:
                found = fresh.pop()[0]
            idle[:] = fresh
    for client in expired:
        _close(client)
    return (found, True) if found is not None else (_sign_in(account), False)


def _set_timeout(client, seconds):
    sock = getattr(client, 'sock', None)
    if sock is not None:
        sock.settimeout(seconds)


def _checkin(account, client):
    with _pool_lock:
        idle = _pool.setdefault(_pool_key(account), [])
        if len(idle) < POOL_SIZE:
            idle.append((client, time.time()))
            return
    _close(client)


@contextmanager
def mailbox(account, folder, readonly=True):
    """(client, message count) with `folder` selected, on a reused connection when a fresh one is idle."""
    client, keep = None, False
    try:
        for attempt in (1, 2):
            client, reused = _checkout(account)
            try:
                if reused:
                    _set_timeout(client, PROBE_TIMEOUT)
                count = ok(client.select('"' + folder + '"', readonly=readonly))
                if reused:
                    _set_timeout(client, IO_TIMEOUT)
                break
            except (OSError, imaplib.IMAP4.abort):
                # The server or network dropped an idle connection: sign in afresh, once.
                _close(client)
                client = None
                if not reused or attempt == 2:
                    raise
        try:
            yield client, int(count[0])
        except HTTPException:
            keep = True  # the server answered, so the connection is still good
            raise
        keep = True
    except (OSError, imaplib.IMAP4.error, ValueError):
        raise HTTPException(503, 'Mailbox unavailable or credentials rejected') from None
    finally:
        if client is not None:
            if keep:
                _checkin(account, client)
            else:
                _close(client)


def summary(raw, metadata, folder, detail=False, mark_read=True):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = (getaddresses([str(message.get('From', ''))]) or [('', '')])[0]
    recipient = (getaddresses([str(message.get('To', ''))]) or [('', '')])[0]
    try:
        date = parsedate_to_datetime(str(message.get('Date', '')))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        date = datetime.now(timezone.utc)
    uid = re.search(rb'\bUID (\d+)', metadata)
    size = re.search(rb'\bRFC822\.SIZE (\d+)', metadata)
    flags = set(imaplib.ParseFlags(metadata))
    row = dict(uid=int(uid[1]) if uid else 0, subject=str(message.get('Subject') or '(no subject)'),
        **{'from': sender[0] or sender[1]}, fromEmail=sender[1], to=recipient[0] or recipient[1], toEmail=recipient[1],
        date=date.isoformat(), preview='', read=b'\\Seen' in flags, starred=b'\\Flagged' in flags,
        hasAttachment=False, folder=folder, size=int(size[1]) if size else None)
    if detail:
        plain = message.get_body(preferencelist=('plain',))
        markup = message.get_body(preferencelist=('html',))
        body = plain.get_content() if plain else ''
        html = markup.get_content() if markup else None
        for part in message.walk():
            if part.get_content_disposition() == 'attachment':
                row['hasAttachment'] = True
            cid = str(part.get('Content-ID') or '').strip('<>')
            if html and cid and part.get_content_maintype() == 'image':
                data = base64.b64encode(part.get_payload(decode=True) or b'').decode('ascii')
                html = html.replace('cid:' + cid, f'data:{part.get_content_type()};base64,{data}')
        row.update(body=body, htmlBody=html, preview=body[:120])
        if mark_read:
            row['read'] = True
    return row


def search_uids(client, query):
    """UIDs matching `query`, oldest first. Gmail gets its own search syntax; other servers search the text."""
    client.literal = query.encode('utf-8')
    key = 'X-GM-RAW' if 'X-GM-EXT-1' in client.capabilities else 'TEXT'
    return [int(x) for x in (ok(client.uid('SEARCH', 'CHARSET', 'UTF-8', key))[0] or b'').split()]


def unread_count(client, mailbox_name):
    status = ok(client.status('"' + mailbox_name + '"', '(UNSEEN)'))
    found = re.search(rb'UNSEEN (\d+)', status[0] or b'')
    return int(found[1]) if found else None


@router.get('/list')
def list_mail(accountId: Annotated[int | None, Query(gt=0)] = None,
              folder: Folder = 'inbox', page: Annotated[int, Query(ge=1)] = 1,
              q: Annotated[str, Query(max_length=200)] = ''):
    account = account_for(accountId)
    mailbox_name = FOLDERS[folder]
    query = q.strip()
    with mailbox(account, mailbox_name) as (client, total):
        unread = unread_count(client, mailbox_name) if folder == 'inbox' else None
        if query:
            uids = search_uids(client, query)
            total = len(uids)
            chosen = uids[::-1][(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
            data = ok(client.uid('FETCH', ','.join(map(str, chosen)), f'(UID FLAGS RFC822.SIZE {HEADERS})')) if chosen else []
            rows = sorted((summary(item[1], item[0], mailbox_name) for item in data if isinstance(item, tuple)),
                key=lambda row: row['uid'], reverse=True)
        else:
            end = total - (page - 1) * PAGE_SIZE
            if end <= 0:
                rows = []
            else:
                data = ok(client.fetch(f'{max(1, end - PAGE_SIZE + 1)}:{end}', f'(UID FLAGS RFC822.SIZE {HEADERS})'))
                rows = [summary(item[1], item[0], mailbox_name) for item in data if isinstance(item, tuple)]
                rows.reverse()
    return {'emails': rows, 'total': total, 'unread': unread, 'accountId': account.id, 'folder': folder}


@router.get('/preload')
def preload(uids: Annotated[str, Query(pattern=r'^\d{1,10}(,\d{1,10}){0,9}$')],
            accountId: Annotated[int | None, Query(gt=0)] = None, folder: Folder = 'inbox'):
    """Up to 10 messages ahead of time, read with PEEK so none is marked as read.
    One round trip: each message is fetched up to the size limit, and cut-off ones are dropped."""
    wanted = list(dict.fromkeys(int(x) for x in uids.split(',') if int(x) > 0))[:PRELOAD_MAX]
    if not wanted:
        return {'emails': []}
    mailbox_name = FOLDERS[folder]
    with mailbox(account_for(accountId), mailbox_name) as (client, _):
        data = ok(client.uid('FETCH', ','.join(map(str, wanted)),
            f'(UID FLAGS RFC822.SIZE BODY.PEEK[]<0.{PRELOAD_MESSAGE_BYTES}>)'))
    emails, budget = [], PRELOAD_BYTES
    for index, item in enumerate(data):
        if not isinstance(item, tuple):
            continue
        # Items the server sends after the message text arrive in the next element.
        after = data[index + 1] if index + 1 < len(data) and isinstance(data[index + 1], bytes) else b''
        metadata = item[0] + b' ' + after
        size = re.search(rb'\bRFC822\.SIZE (\d+)', metadata)
        if size is None or int(size[1]) > min(PRELOAD_MESSAGE_BYTES, budget):
            continue
        budget -= int(size[1])
        emails.append(summary(item[1], metadata, mailbox_name, detail=True, mark_read=False))
    return {'emails': emails}


@router.get('/{uid}')
def detail(uid: int, accountId: Annotated[int | None, Query(gt=0)] = None, folder: Folder = 'inbox'):
    if uid <= 0:
        raise HTTPException(422, 'Invalid message UID')
    account = account_for(accountId)
    mailbox_name = FOLDERS[folder]
    with mailbox(account, mailbox_name, readonly=False) as (client, _):
        rows = ok(client.uid('FETCH', str(uid), '(UID FLAGS BODY.PEEK[])'))
        message = next((item for item in rows if isinstance(item, tuple)), None)
        if message is None:
            raise HTTPException(404, 'Email not found')
        result = summary(message[1], message[0], mailbox_name, detail=True)
        ok(client.uid('STORE', str(uid), '+FLAGS.SILENT', '(\\Seen)'))
        return result


class FlagBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    read: bool | None = None
    starred: bool | None = None


@router.patch('/{uid}')
def flags(uid: int, body: FlagBody, accountId: Annotated[int | None, Query(gt=0)] = None, folder: Folder = 'inbox'):
    if uid <= 0:
        raise HTTPException(422, 'Invalid message UID')
    with mailbox(account_for(accountId), FOLDERS[folder], readonly=False) as (client, _):
        for value, flag in ((body.read, '\\Seen'), (body.starred, '\\Flagged')):
            if value is not None:
                ok(client.uid('STORE', str(uid), '+FLAGS.SILENT' if value else '-FLAGS.SILENT', '(' + flag + ')'))
    return {'ok': True}


@router.delete('/{uid}')
def trash(uid: int, accountId: Annotated[int | None, Query(gt=0)] = None, folder: Folder = 'inbox'):
    if uid <= 0:
        raise HTTPException(422, 'Invalid message UID')
    if folder == 'trash':
        return {'ok': True}
    with mailbox(account_for(accountId), FOLDERS[folder], readonly=False) as (client, _):
        if 'MOVE' not in client.capabilities:
            raise HTTPException(409, 'This mail server does not support moving messages to Trash')
        ok(client.uid('MOVE', str(uid), '"[Gmail]/Trash"'))
    return {'ok': True}
