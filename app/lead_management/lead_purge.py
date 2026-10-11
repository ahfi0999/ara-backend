"""Permanent removal of already deleted leads, with dependency rollback."""
import json
from fastapi import APIRouter,HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead
from .views import user_party

router=APIRouter(prefix='/api/lead-management/leads',tags=['Lead Management lifecycle'])


@router.delete('/{reference}/purge')
def purge(reference:str,user:LeadAdmin):
    try:
        with tenant_session(user.tenant_id) as session:
            row=find_lead(session,user,reference)
            params=dict(tenant=user.tenant_id,party=row['party_id'],work=row['id'])
            name=session.scalar(text('SELECT name FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),params)
            if name is None:raise HTTPException(404,'Lead not found')
            if not session.scalar(text('SELECT id FROM work_item WHERE tenant_id=:tenant AND id=:work FOR UPDATE'),params):raise HTTPException(404,'Lead not found')
            roles=session.execute(text('SELECT role,valid_to FROM party_role WHERE tenant_id=:tenant AND party_id=:party FOR UPDATE'),params).mappings().all()
            if any(role['role']=='learner' and role['valid_to'] is None for role in roles):raise HTTPException(409,'Converted learners cannot be purged here')
            if any(role['role']=='lead' and role['valid_to'] is None for role in roles):raise HTTPException(409,'Lead is still active. Soft-delete it first.')
            session.execute(text("""INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
                VALUES (:tenant,'user',:actor,'lead_purged','lead',:work,CAST(:context AS jsonb))"""),
                dict(**params,actor=user_party(session,user),context=json.dumps({'partyId':str(row['party_id']),'name':name})))
            for table in ('activity','agent_assignment','lead_score_signal','lead'):
                session.execute(text(f'DELETE FROM {table} WHERE tenant_id=:tenant AND work_item_id=:work'),params)
            session.execute(text("DELETE FROM party_role WHERE tenant_id=:tenant AND party_id=:party AND role='lead'"),params)
            session.execute(text('DELETE FROM work_item WHERE tenant_id=:tenant AND id=:work'),params)
            if not session.scalar(text('SELECT 1 FROM party_role WHERE tenant_id=:tenant AND party_id=:party LIMIT 1'),params):
                session.execute(text('DELETE FROM party WHERE tenant_id=:tenant AND id=:party'),params)
    except IntegrityError:
        raise HTTPException(409,'This lead has linked records. No records were removed.') from None
    return {'ok':True}
