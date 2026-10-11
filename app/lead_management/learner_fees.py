"""Exact-decimal learner fee ledger with bounded receipts and atomic audit history."""
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .learner_assignments import lock_party,log

router=APIRouter(prefix='/api/lead-management/learners',tags=['Lead Management learner fees'])
COLUMNS={'feeQuoted':'fee_quoted','feePaid':'fee_paid','dueDate':'due_date','paymentStatus':'payment_status',
         'paymentProofs':'payment_proofs','feeNotes':'fee_notes'}
LABELS={'feeQuoted':'Fee quoted','feePaid':'Fee paid','dueDate':'Due date','paymentStatus':'Payment status','paymentProofs':'Payment proof','feeNotes':'Notes'}
SELECT='''fee_quoted::text AS "feeQuoted",fee_paid::text AS "feePaid",due_date AS "dueDate",payment_status AS "paymentStatus",
          payment_proof_url AS "paymentProofUrl",payment_proofs AS "paymentProofs",fee_notes AS "feeNotes"'''


class FeePatch(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    feeQuoted:Decimal|None=Field(default=None,ge=0,allow_inf_nan=False)
    feePaid:Decimal|None=Field(default=None,ge=0,allow_inf_nan=False)
    dueDate:date|None=None
    paymentStatus:Literal['pending','paid','refund','on_hold']|None=None
    paymentProofs:list[str]|None=None
    feeNotes:str|None=None

    @model_validator(mode='before')
    @classmethod
    def empty_values(cls,data):
        if isinstance(data,dict):
            return {key:None if isinstance(value,str) and not value.strip() else value for key,value in data.items()}
        return data

    @field_validator('paymentProofs')
    @classmethod
    def bounded_receipts(cls,value):
        if value is None:
            raise ValueError('paymentProofs must be an array')
        cleaned=[item.strip() for item in value if item.strip()]
        if any(len(item.encode('utf-8'))>6500000 for item in cleaned) or sum(len(item.encode('utf-8')) for item in cleaned)>26000000:
            raise HTTPException(413,'Payment proofs are too large')
        return cleaned

    @field_validator('feeNotes')
    @classmethod
    def notes_limit(cls,value):
        return value[:2000] if value else None

    @model_validator(mode='after')
    def has_fields(self):
        if not self.model_fields_set:
            raise ValueError('No fields to update')
        return self


def formatted(field,value):
    if field=='paymentProofs':
        count=len(value or [])
        return 'none' if not count else f"{count} receipt{'s' if count!=1 else ''}"
    if value is None or value=='':
        return 'â€”'
    if field in ('feeQuoted','feePaid'):
        return 'â‚¹'+str(value)
    if field=='paymentStatus':
        return {'pending':'Pending','paid':'Paid','refund':'Refund','on_hold':'On hold'}[value]
    value=str(value)
    return value[:37]+'â€¦' if field=='feeNotes' and len(value)>40 else value


@router.patch('/{party_id}/fee')
def update_fee(party_id:UUID,body:FeePatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=lock_party(session,user,party_id,learner=True)
        before=session.execute(text('SELECT id,'+SELECT+" FROM enrolment WHERE tenant_id=:tenant AND party_id=:party ORDER BY (status='active') DESC,created_at DESC LIMIT 1 FOR UPDATE"),params).mappings().first()
        if not before:
            raise HTTPException(404,'Learner enrolment not found')
        after=update_enrolment_fee(session,user,party_id,before,body)
    return {'ok':True,'fee':after}


def update_enrolment_fee(session,user,party_id,before,body):
    params={'tenant':user.tenant_id,'party':party_id}
    changes={COLUMNS[key]:value for key,value in body.model_dump(exclude_unset=True).items()}
    if 'payment_proofs' in changes:
        changes['payment_proof_url']=changes['payment_proofs'][0] if changes['payment_proofs'] else None
    assignments=','.join(f'{key}=:set_{key}' for key in changes)
    after=dict(session.execute(text(f'UPDATE enrolment SET {assignments} WHERE tenant_id=:tenant AND id=:id RETURNING '+SELECT),
            {**params,'id':before['id'],**{'set_'+key:value for key,value in changes.items()}}).mappings().one())
    diffs=[]
    for key in COLUMNS:
        old,new=before[key],after[key]
        if key=='paymentProofs':old,new=old or [],new or []
        if old!=new:
            diffs.append(f'{LABELS[key]}: {formatted(key,old)} â†’ {formatted(key,new)}')
    if diffs:
        log(session,user,party_id,'Fee ledger updated','Updated fee ledger â€” '+'; '.join(diffs)+'.',{'changes':diffs})

    return after
