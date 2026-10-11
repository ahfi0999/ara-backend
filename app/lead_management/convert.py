"""Atomic lead enrollment transitions, preserving the existing two entry points."""
import json
from decimal import Decimal,InvalidOperation
from uuid import UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead,activity
from .learner_assignments import lock_party
from .views import user_party

router=APIRouter(prefix='/api/lead-management/leads',tags=['Lead Management conversion'])


class ConvertBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    programId:UUID|None=None
    # Older callers send this legacy field; the source route uses the recorded ledger.
    pricePaid:str|None=None


def next_number(session):
    return session.scalar(text("SELECT 'ENR-' || lpad(nextval('seq_enrolment')::text,5,'0')"))


def transition(reference,body,user,*,direct):
    with tenant_session(user.tenant_id) as session:
        work=find_lead(session,user,reference)
        params={**lock_party(session,user,work['party_id']),'work':work['id']}
        lead=session.execute(text('SELECT * FROM lead WHERE tenant_id=:tenant AND work_item_id=:work FOR UPDATE'),params).mappings().first()
        if not lead:
            raise HTTPException(404,'Lead not found')
        program_id=body.programId or lead['program_id']
        if not program_id:
            raise HTTPException(400,'Lead has no program — set one before enrolling')
        program=session.execute(text('SELECT id,name,price::text AS price,enabled FROM program WHERE tenant_id=:tenant AND id=:program'),{**params,'program':program_id}).mappings().first()
        if not program:
            raise HTTPException(404,'Program not found')
        if not program['enabled']:
            raise HTTPException(409,'Program is inactive')
        roles=session.execute(text("SELECT role FROM party_role WHERE tenant_id=:tenant AND party_id=:party AND role IN ('learner','enrolled') AND valid_to IS NULL"),params).scalars().all()
        if 'learner' in roles:
            raise HTTPException(409,'Lead is already a learner')
        if 'enrolled' in roles:
            raise HTTPException(409,'Lead is already enrolled; use the enrollment record for conversion')
        try:
            quoted=Decimal(lead['value']) if lead['value'] else None
            if quoted is not None and (not quoted.is_finite() or quoted<0):
                raise InvalidOperation()
        except InvalidOperation:
            raise HTTPException(400,'Price quoted must be a non-negative number before enrolling') from None
        target='learner' if direct else 'enrolled'
        session.execute(text("UPDATE party_role SET valid_to=CURRENT_DATE-1 WHERE tenant_id=:tenant AND party_id=:party AND role='lead' AND valid_to IS NULL"),params)
        session.execute(text('''INSERT INTO party_role(tenant_id,party_id,role,valid_from) VALUES (:tenant,:party,:role,CURRENT_DATE)
            ON CONFLICT(party_id,role,valid_from) DO UPDATE SET valid_to=NULL'''),{**params,'role':target})
        enrollment=session.scalar(text('''INSERT INTO enrolment(tenant_id,number,party_id,program_id,deal_id,status,
            price_paid,fee_due,due_date,registered_date,payment_proof_url,fee_quoted,fee_paid,payment_status,payment_proofs)
            VALUES (:tenant,:number,:party,:program,:work,:status,:price,:due,:date,:registered,:proof,:quoted,:paid,'pending',:proofs) RETURNING id'''),
            {**params,'number':next_number(session),'program':program['id'],'status':'active' if direct else 'pending',
             'price':lead['fee_paid'] if lead['fee_paid'] is not None else program['price'],'due':lead['fee_due'],'date':lead['due_date'],
             'registered':lead['registered_date'],'proof':lead['payment_proof_url'],'quoted':quoted,'paid':lead['fee_paid'],
             'proofs':[lead['payment_proof_url']] if lead['payment_proof_url'] else []})
        session.execute(text("UPDATE lead SET stage='won',stage_label='Enrolled' WHERE tenant_id=:tenant AND work_item_id=:work"),params)
        session.execute(text("UPDATE work_item SET state='closed_won' WHERE tenant_id=:tenant AND id=:work"),params)
        name=session.scalar(text('SELECT name FROM party WHERE tenant_id=:tenant AND id=:party'),params)
        detail=f"Converted {name} to a learner — enrolled into {program['name']}." if direct else f"Enrolled {name} into {program['name']} — pending payment verification."
        activity(session,user,work,'Lead → Learner' if direct else 'Lead → Enrolled',detail,{'when':'Just now','quote':None,'program':program['name']})
        session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,:action,'work_item',:work,CAST(:context AS jsonb))'''),
            {**params,'actor':user_party(session,user),'action':'lead_to_'+target,'context':json.dumps({'partyId':str(work['party_id']),'programId':str(program['id'])})})
        return {'ok':True,'partyId':work['party_id'],'enrolmentId':enrollment,'program':dict(program)}


@router.post('/{reference}/enroll')
def enroll(reference:str,body:ConvertBody,user:LeadAdmin):
    return transition(reference,body,user,direct=False)


@router.post('/{reference}/convert')
def convert(reference:str,body:ConvertBody,user:LeadAdmin):
    return transition(reference,body,user,direct=True)
