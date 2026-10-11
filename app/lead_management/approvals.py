"""Record draft decisions and audit them; a decision is not proof of delivery."""
import json
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import activity
from .views import user_party

router=APIRouter(prefix='/api/lead-management/approvals',tags=['Lead Management approvals'])


class DecisionBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    decision:Literal['approve','reject']
    proposed:dict|None=None

    @field_validator('proposed')
    @classmethod
    def bounded_proposal(cls,value):
        if len(json.dumps(value))>200000:
            raise ValueError('Draft is too large')
        return value


@router.post('/{approval_id}/decide')
def decide(approval_id:UUID,body:DecisionBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={'tenant':user.tenant_id,'id':approval_id}
        row=session.execute(text('''SELECT a.status,a.work_item_id,a.action_type,wi.party_id
            FROM approval a LEFT JOIN work_item wi ON wi.id=a.work_item_id
            WHERE a.tenant_id=:tenant AND a.id=:id FOR UPDATE OF a'''),params).mappings().first()
        if not row:
            raise HTTPException(404,'Approval not found')
        if row['status']!='pending':
            raise HTTPException(409,'Approval is no longer pending')
        status='approved' if body.decision=='approve' else 'rejected'
        if body.proposed is not None:
            session.execute(text('UPDATE approval SET proposed=CAST(:proposed AS jsonb) WHERE tenant_id=:tenant AND id=:id'),
                            {**params,'proposed':json.dumps(body.proposed)})
        session.execute(text('UPDATE approval SET status=:status,decided_at=NOW() WHERE tenant_id=:tenant AND id=:id'),{**params,'status':status})
        verb='Approved' if body.decision=='approve' else 'Rejected'
        if row['work_item_id']:
            activity(session,user,{'id':row['work_item_id'],'party_id':row['party_id']},verb,
                     f"{verb} the {row['action_type'].replace('_',' ')} draft.",
                     {'when':'Just now','quote':None,'approvalId':str(approval_id)})
        session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,:action,'approval',:id,CAST(:context AS jsonb))'''),
            {**params,'actor':user_party(session,user),'action':'approval_'+status,
             'context':json.dumps({'workItemId':str(row['work_item_id']) if row['work_item_id'] else None,'actionType':row['action_type']})})
    return {'ok':True,'status':status}
