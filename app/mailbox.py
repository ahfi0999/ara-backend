import base64
import imaplib
import re
import ssl
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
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


@contextmanager
def mailbox(account, folder, readonly=True):
    client = None
    try:
        client = imaplib.IMAP4_SSL(account.imapHost, account.imapPort, ssl_context=ssl.create_default_context(), timeout=20)
        ok(client.login(account.email, account.appPassword))
        count = ok(client.select('"' + folder + '"', readonly=readonly))
        yield client, int(count[0])
    except (OSError, imaplib.IMAP4.error, ValueError):
        raise HTTPException(503, 'Mailbox unavailable or credentials rejected') from None
    finally:
        if client:
            try:
                # Logout without CLOSE/EXPUNGE: never delete unrelated flagged mail.
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass


def summary(raw, metadata, folder, detail=False):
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
    flags = set(imaplib.ParseFlags(metadata))
    row = dict(uid=int(uid[1]) if uid else 0, subject=str(message.get('Subject') or '(no subject)'),
        **{'from': sender[0] or sender[1]}, fromEmail=sender[1], to=recipient[0] or recipient[1], toEmail=recipient[1],
        date=date.isoformat(), preview='', read=b'\\Seen' in flags, starred=b'\\Flagged' in flags,
        hasAttachment=False, folder=folder)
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
        row.update(body=body, htmlBody=html, preview=body[:120], read=True)
    return row


@router.get('/list')
def list_mail(accountId: Annotated[int | None, Query(gt=0)] = None,
              folder: Folder = 'inbox', page: Annotated[int, Query(ge=1)] = 1):
    account = account_for(accountId)
    mailbox_name = FOLDERS[folder]
    with mailbox(account, mailbox_name) as (client, total):
        end = total - (page - 1) * 50
        if end <= 0:
            rows = []
        else:
            data = ok(client.fetch(f'{max(1,end-49)}:{end}', '(UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)])'))
            rows = [summary(item[1], item[0], mailbox_name) for item in data if isinstance(item, tuple)]
            rows.reverse()
    return {'emails': rows, 'total': total, 'accountId': account.id, 'folder': folder}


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
        if b'MOVE' not in client.capabilities:
            raise HTTPException(409, 'This mail server does not support moving messages to Trash')
        ok(client.uid('MOVE', str(uid), '"[Gmail]/Trash"'))
    return {'ok': True}
