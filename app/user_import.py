import csv
import html
import io
import re
import secrets
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from .auth import require_permission
from .config import get_settings
from .identity_admin import management_write
from .mail_transport import send_system_html
from .models import User
from .orm import unit_of_work
from .user_admin import roles_list, sync_role

router = APIRouter(prefix='/api/lms/users', tags=['User import'])


@router.get('/import-template', dependencies=[Depends(require_permission('read:users'))])
def template():
    return Response('name,email\r\nJohn Doe,johndoe@example.com\r\n', media_type='text/csv',
        headers={'Content-Disposition': 'attachment; filename="import_users_template.csv"'})


def parse_csv(data: bytes):
    if len(data) > 2 * 1024 * 1024:
        raise HTTPException(413, 'CSV must be at most 2 MB')
    try:
        reader = csv.DictReader(io.StringIO(data.decode('utf-8-sig'), newline=''))
        if not {'name', 'email'}.issubset(reader.fieldnames or []):
            raise ValueError()
        records = []
        emails = set()
        for row in reader:
            name = (row.get('name') or '').strip()
            email = (row.get('email') or '').strip().lower()
            if not name or len(name)>200 or len(email)>254 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):
                raise ValueError()
            if email in emails:
                raise ValueError()
            emails.add(email)
            records.append({'name': name, 'email': email})
            if len(records)>200:
                raise ValueError()
        if not records:
            raise ValueError()
        return records
    except (UnicodeError, csv.Error, ValueError):
        raise HTTPException(422, 'Provide a UTF-8 CSV with name and email columns, 1-200 valid rows, and no duplicate emails') from None


def invitation(name, ticket):
    url = html.escape(ticket, quote=True)
    return ('<div style="font-family:Arial,sans-serif;color:#101c30"><h2>Welcome to Fiona Solutions</h2>'
        f'<p>Hello {html.escape(name)},</p><p>You have been invited to our Learning Management System.</p>'
        f'<p><a style="background:#007cb5;color:white;padding:12px 20px;border-radius:8px" href="{url}">Set your password</a></p>'
        '<p>For help, contact support@fionasolutions.com.</p></div>')


@router.post('/import', dependencies=[Depends(require_permission('create:users'))])
def import_users(csv: Annotated[UploadFile, File()]):
    records = parse_csv(csv.file.read(2 * 1024 * 1024 + 1))
    roles = roles_list()
    role = next((r for r in roles if r['name'] == 'trainee'), None)
    if not role:
        raise HTTPException(503, 'The trainee role is not configured correctly')
    created, failed = [], []
    for row in records:
        try:
            user = management_write('POST', 'users', {**row, 'password': secrets.token_urlsafe(32) + 'Aa1!',
                'connection': get_settings().auth0_db_connection_name, 'email_verified': True})
            user_id = user['user_id']
            management_write('POST', 'users/' + quote(user_id, safe='') + '/roles', {'roles': [role['id']]})
            with unit_of_work() as db:
                sync_role(db, user_id, row, 'trainee')
                trainee_id = db.get(User, user_id).traineeId
            created.append({'email': row['email'], 'traineeId': trainee_id})
            ticket = management_write('POST', 'tickets/password-change', {'user_id': user_id})
            send_system_html(row['email'], 'Welcome to Fiona Solutions', invitation(row['name'], ticket['ticket']))
        except Exception:
            # Preserve partial progress; never automatically delete a created identity.
            failed.append(row['email'])
    return {'result': 'partial' if failed else 'success', 'created': created, 'failed': failed}
