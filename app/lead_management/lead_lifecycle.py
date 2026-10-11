"""Soft deletion and restoration preserve records and atomically append audits."""
import json
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead, activity
from .views import user_party

router = APIRouter(prefix='/api/lead-management/leads', tags=['Lead Management lifecycle'])
DELETED_SQL = Path(__file__).with_name('deleted_leads.sql').read_text(encoding='utf-8')


@router.get('/deleted')
def deleted_leads(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'leads': [dict(row) for row in session.execute(text(DELETED_SQL), {'tenant': user.tenant_id}).mappings()]}


def change_role(session, user, reference, *, restore=False, bulk=False):
    lead = find_lead(session, user, reference)
    params = {'tenant': user.tenant_id, 'party': lead['party_id']}
    name = session.scalar(text('SELECT name FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'), params)
    if name is None:
        raise HTTPException(404, 'Lead not found')
    roles = session.execute(text('SELECT id,role,valid_to FROM party_role WHERE tenant_id=:tenant AND party_id=:party FOR UPDATE'), params).mappings().all()
    if any(row['role'] == 'learner' and row['valid_to'] is None for row in roles):
        raise HTTPException(409, 'Lead has been converted to a learner; cannot be changed here.')
    active = any(row['role'] == 'lead' and row['valid_to'] is None for row in roles)
    if restore:
        if active:
            raise HTTPException(409, 'Lead is already active.')
        closed = [row for row in roles if row['role'] == 'lead' and row['valid_to'] is not None]
        if not closed:
            raise HTTPException(409, 'No deleted lead role to restore.')
        latest = max(closed, key=lambda row: row['valid_to'])
        session.execute(text('UPDATE party_role SET valid_to=NULL WHERE tenant_id=:tenant AND id=:id'),
                        {'tenant': user.tenant_id, 'id': latest['id']})
        verb, kind, action, detail = 'Restored', 'restore', 'lead_restored', f'Lead "{name}" restored.'
    else:
        if not active:
            raise HTTPException(409, 'Lead is already deleted.')
        session.execute(text("UPDATE party_role SET valid_to=CURRENT_DATE WHERE tenant_id=:tenant AND party_id=:party AND role='lead' AND valid_to IS NULL"), params)
        verb, kind, action = 'Deleted', 'delete-bulk' if bulk else 'delete', 'lead_deleted'
        detail = f'Lead "{name}" deleted (soft{", bulk action" if bulk else ""}).'
    activity(session, user, lead, verb, detail, {'when': 'Just now', 'kind': kind})
    context = {'partyId': str(lead['party_id']), 'name': name}
    if bulk:
        context['bulk'] = True
    session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
        VALUES (:tenant,'user',:actor,:action,'lead',:target,CAST(:context AS jsonb))'''),
        {'tenant': user.tenant_id, 'actor': user_party(session, user), 'action': action,
         'target': lead['id'], 'context': json.dumps(context)})


@router.post('/{reference}/restore')
def restore_lead(reference: str, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        change_role(session, user, reference, restore=True)
    return {'ok': True}


@router.delete('/{reference}')
def delete_lead(reference: str, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        change_role(session, user, reference)
    return {'ok': True}


class BulkDeleteBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ids: list[UUID] = Field(min_length=1, max_length=500)


@router.post('/bulk-delete')
def bulk_delete(body: BulkDeleteBody, user: LeadAdmin):
    deleted, failed = 0, []
    with tenant_session(user.tenant_id) as session:
        for lead_id in body.ids:
            try:
                # Database errors must not leave the enclosing transaction aborted.
                with session.begin_nested():
                    change_role(session, user, str(lead_id), bulk=True)
                deleted += 1
            except HTTPException as error:
                failed.append({'id': str(lead_id), 'error': error.detail})
            except SQLAlchemyError:
                failed.append({'id': str(lead_id), 'error': 'Could not delete lead'})
    return {'ok': True, 'deleted': deleted, 'failed': failed}
