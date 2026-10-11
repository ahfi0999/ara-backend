"""Tenant-scoped lead notes with atomic, append-only edit attribution."""
import json
import re
from datetime import datetime, timezone
from uuid import UUID
from typing import Literal
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party

router = APIRouter(prefix='/api/lead-management/leads', tags=['Lead Management notes'])


class NoteBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=200000)


def find_lead(session, user, reference):
    try:
        value, column = str(UUID(reference)), 'id'
    except ValueError:
        value, column = reference, 'number'
    row = session.execute(text(f"SELECT id,party_id FROM work_item WHERE tenant_id=:tenant AND {column}=:value AND type='lead'"),
                          {'tenant': user.tenant_id, 'value': value}).mappings().first()
    if not row:
        raise HTTPException(404, 'Lead not found')
    return row


def activity(session, user, lead, verb, detail, payload):
    if lead['id'] is not None and not session.scalar(text('SELECT id FROM work_item WHERE tenant_id=:tenant AND id=:id FOR KEY SHARE'),
        {'tenant':user.tenant_id,'id':lead['id']}):
        raise HTTPException(404,'Record no longer exists')
    return session.scalar(text('''INSERT INTO activity
        (tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,payload,ts)
        VALUES (:tenant,:work,:party,'user',:actor,:name,:verb,:detail,'you',CAST(:payload AS jsonb),NOW()) RETURNING id'''),
        {'tenant': user.tenant_id, 'work': lead['id'], 'party': lead['party_id'],
         'actor': user_party(session, user), 'name': user.name or 'You', 'verb': verb,
         'detail': detail, 'payload': json.dumps(payload)})


@router.post('/{reference}/notes', status_code=201)
def add_note(reference: str, body: NoteBody, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lead = find_lead(session, user, reference)
        note_id = activity(session, user, lead, 'Note', body.text,
                           {'when': 'Just now', 'quote': None, 'kind': 'note', 'byUserId': user.user_id})
    return {'ok': True, 'id': note_id}


def snippet(value):
    compact = re.sub(r'\s+', ' ', value or '').strip()
    return compact[:80] + ('…' if len(compact) > 80 else '')


@router.patch('/{reference}/notes/{activity_id}')
def edit_note(reference: str, activity_id: UUID, body: NoteBody, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lead = find_lead(session, user, reference)
        row = session.execute(text('''SELECT detail,payload,verb FROM activity
            WHERE tenant_id=:tenant AND id=:id AND work_item_id=:work FOR UPDATE'''),
            {'tenant': user.tenant_id, 'id': activity_id, 'work': lead['id']}).mappings().first()
        if not row:
            raise HTTPException(404, 'Note not found')
        payload = dict(row['payload']) if isinstance(row['payload'], dict) else {}
        if row['verb'] != 'Note' and payload.get('kind') != 'note':
            raise HTTPException(400, 'Activity is not an editable note')
        if row['detail'] == body.text:
            return {'ok': True}
        edits = payload.get('edits') if isinstance(payload.get('edits'), list) else []
        payload.update(kind='note', edits=[*edits, {'at': datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
            'previous': row['detail'], 'by': user.name or 'You', 'byUserId': user.user_id}])
        session.execute(text('UPDATE activity SET detail=:detail,payload=CAST(:payload AS jsonb) WHERE tenant_id=:tenant AND id=:id'),
                        {'detail': body.text, 'payload': json.dumps(payload), 'tenant': user.tenant_id, 'id': activity_id})
        previous, following = snippet(row['detail']), snippet(body.text)
        activity(session, user, lead, 'Note edited', f'Edited a note: "{previous}" → "{following}"',
                 {'when': 'Just now', 'quote': None, 'kind': 'note_edit', 'noteId': str(activity_id),
                  'previous': previous, 'next': following, 'byUserId': user.user_id})
    return {'ok': True}


class CommunicationBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: Literal['email', 'schedule']
    subject: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=200000)
    when: str | None = Field(default=None, max_length=100)

    @model_validator(mode='after')
    def required_content(self):
        if self.kind == 'email' and not self.body:
            raise ValueError('body required for email')
        if self.kind == 'schedule':
            if not self.when:
                raise ValueError('when required for schedule')
            datetime.fromisoformat(self.when.replace('Z', '+00:00'))
        return self


@router.post('/{reference}/comms', status_code=201)
def log_communication(reference: str, body: CommunicationBody, user: LeadAdmin):
    # This existing endpoint records communication; actual delivery is a separate workflow.
    payload = {'when': 'Just now', 'quote': None, 'kind': body.kind, 'subject': body.subject or None}
    if body.kind == 'email':
        verb = 'Email'
        detail = f'{body.subject}\n\n{body.body}' if body.subject else body.body
    else:
        verb = 'Scheduled'
        detail = f"Follow-up scheduled for {body.when}{' — ' + body.subject if body.subject else ''}."
        payload['scheduledAt'] = body.when
    with tenant_session(user.tenant_id) as session:
        activity(session, user, find_lead(session, user, reference), verb, detail, payload)
    return {'ok': True}
