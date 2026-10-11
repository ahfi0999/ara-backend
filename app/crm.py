from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select, update
from .auth import Principal, require_permission
from .config import get_settings
from .models import CRM, CRMActivity, User, TrainingProgram, record
from .orm import unit_of_work
from .storage import upload_file, remove_stored_files, managed_key, s3_client

router=APIRouter(prefix='/api/lms/crm',tags=['LMS CRM'],dependencies=[Depends(require_permission('admin:dashboards'))])


class CRMBody(BaseModel):
    firstName: str = Field(min_length=1,max_length=100)
    lastName: str = Field(min_length=1,max_length=100)
    phoneNumber: str = Field(min_length=5,max_length=30)
    email: str = Field(max_length=254)
    totalFee: Decimal = Field(ge=0,max_digits=12,decimal_places=2)
    paid: Decimal = Field(ge=0,max_digits=12,decimal_places=2)
    dueDate: datetime | None = None
    trainingProgramId: int = Field(gt=0)
    assignedTrainer: str = Field(min_length=1,max_length=200)
    status: Literal['LEAD','ENROLLED','ACTIVE','COMPLETED','DROPPED']='ENROLLED'
    followUpDate: datetime | None = None
    notes: str | None = Field(default=None,max_length=5000)

    @field_validator('email')
    @classmethod
    def valid_email(cls,value):
        import re
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',value):
            raise ValueError('Invalid email')
        return value.strip().lower()

    @field_validator('dueDate','followUpDate',mode='before')
    @classmethod
    def empty_dates(cls,value):
        return value or None

    @field_validator('dueDate','followUpDate')
    @classmethod
    def utc_dates(cls,value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value

    @model_validator(mode='after')
    def payments(self):
        if self.paid>self.totalFee:
            raise ValueError('Paid cannot exceed total fee')
        return self


def form_fields(firstName: Annotated[str,Form()],lastName: Annotated[str,Form()],phoneNumber: Annotated[str,Form()],
    email: Annotated[str,Form()],totalFee: Annotated[str,Form()],paid: Annotated[str,Form()],
    trainingProgramId: Annotated[int,Form()],assignedTrainer: Annotated[str,Form()],status: Annotated[str,Form()]='ENROLLED',
    dueDate: Annotated[str,Form()]='',followUpDate: Annotated[str,Form()]='',notes: Annotated[str,Form()]=''):
    try:
        return CRMBody(**locals())
    except ValidationError:
        raise HTTPException(422,'Check CRM fields, dates and payment amounts; paid cannot exceed the total fee') from None


def crm_record(value):
    result=record(value)
    for field in ('totalFee','paid','due'):
        result[field]=format(result[field],'.2f')
    return result


def actor_email(db,principal):
    return db.scalar(select(User.email).where(User.id==principal.subject)) or principal.subject


def activity(db,value,principal,kind,message,deleted=False):
    db.add(CRMActivity(crmId=None if deleted else value.id,subjectName=f'{value.firstName} {value.lastName}',
        type=kind,message=message,actorId=principal.subject,actorEmail=actor_email(db,principal)))


def proof_upload(file):
    if not file:
        return None
    if file.content_type not in ('image/jpeg','application/pdf'):
        raise HTTPException(422,'Proof of payment must be a JPG or PDF file')
    file.file.seek(0,2)
    size=file.file.tell()
    file.file.seek(0)
    if not 0<size<=10*1024*1024:
        raise HTTPException(413,'Proof of payment must be 10 MB or smaller')
    return upload_file(file.file,'crm-proof-'+(file.filename or 'proof'),file.content_type)


@router.post('',status_code=201)
def create(body: Annotated[CRMBody,Depends(form_fields)],principal: Annotated[Principal,Depends(require_permission('admin:dashboards'))],
           proofOfPayment: Annotated[UploadFile | None,File()]=None,
           proofOfPaymentTicket: Annotated[str,Form()]=''):
    url=None
    try:
        with unit_of_work() as db:
            if db.get(TrainingProgram,body.trainingProgramId) is None:
                raise HTTPException(404,'Training program not found')
            from .direct_uploads import resolve_upload
            url=resolve_upload(proofOfPaymentTicket,principal,'crm-proof') if proofOfPaymentTicket else proof_upload(proofOfPayment)
            value=CRM(**body.model_dump(),due=body.totalFee-body.paid,proofOfPayment=url)
            db.add(value)
            db.flush()
            activity(db,value,principal,'CREATED','CRM record created')
            result=crm_record(value)
        return result
    except Exception:
        if url: remove_stored_files([url])
        raise


@router.put('/{crm_id}')
def edit(crm_id:int,body:Annotated[CRMBody,Depends(form_fields)],principal:Annotated[Principal,Depends(require_permission('admin:dashboards'))],
         proofOfPayment:Annotated[UploadFile | None,File()]=None,
         proofOfPaymentTicket: Annotated[str,Form()]=''):
    new_url,old_url=None,None
    try:
        with unit_of_work() as db:
            value=db.scalar(select(CRM).where(CRM.id==crm_id).with_for_update())
            if value is None: raise HTTPException(404,'CRM record not found')
            if value.userId and (body.email!=value.email.strip().lower() or body.trainingProgramId!=value.trainingProgramId):
                raise HTTPException(409,'This record is linked. Manage its existing account/enrollment instead of changing email or training program.')
            if db.get(TrainingProgram,body.trainingProgramId) is None:
                raise HTTPException(404,'Training program not found')
            changes=[]
            if value.status!=body.status: changes.append(('STATUS_CHANGED',f'Status changed to {body.status}'))
            if value.totalFee!=body.totalFee or value.paid!=body.paid: changes.append(('PAYMENT_UPDATED','Payment details updated'))
            if value.followUpDate!=body.followUpDate: changes.append(('FOLLOW_UP_UPDATED','Follow-up date updated'))
            if (value.notes or '')!=(body.notes or ''): changes.append(('NOTE_UPDATED','Notes updated'))
            if proofOfPayment or proofOfPaymentTicket:
                from .direct_uploads import resolve_upload
                new_url=resolve_upload(proofOfPaymentTicket,principal,'crm-proof') if proofOfPaymentTicket else proof_upload(proofOfPayment)
                old_url=value.proofOfPayment
                value.proofOfPayment=new_url
            for key,item in body.model_dump().items(): setattr(value,key,item)
            value.due=body.totalFee-body.paid
            for kind,message in changes or [('UPDATED','CRM record updated')]: activity(db,value,principal,kind,message)
            db.flush()
            result=crm_record(value)
        if old_url: remove_stored_files([old_url])
        return result
    except Exception:
        if new_url: remove_stored_files([new_url])
        raise


@router.delete('/{crm_id}',status_code=204)
def delete(crm_id:int,principal:Annotated[Principal,Depends(require_permission('admin:dashboards'))]):
    with unit_of_work() as db:
        value=db.scalar(select(CRM).where(CRM.id==crm_id).with_for_update())
        if value is None: raise HTTPException(404,'CRM record not found')
        url=value.proofOfPayment
        db.execute(update(CRMActivity).where(CRMActivity.crmId==crm_id).values(crmId=None))
        activity(db,value,principal,'DELETED','CRM record deleted',deleted=True)
        db.delete(value)
    if url: remove_stored_files([url])


def follow_up(crm_id,principal,complete):
    with unit_of_work() as db:
        value=db.scalar(select(CRM).where(CRM.id==crm_id).with_for_update())
        if value is None: raise HTTPException(404,'CRM record not found')
        if complete and not value.followUpDate: raise HTTPException(400,'Set a follow-up date before completing it')
        value.followUpCompletedAt=datetime.now(timezone.utc).replace(tzinfo=None) if complete else None
        value.followUpCompletedBy=actor_email(db,principal) if complete else None
        activity(db,value,principal,'FOLLOW_UP_COMPLETED' if complete else 'FOLLOW_UP_REOPENED',
            'Follow-up marked complete' if complete else 'Follow-up reopened')
        db.flush()
        return crm_record(value)


@router.post('/{crm_id}/follow-up')
def complete(crm_id:int,principal:Annotated[Principal,Depends(require_permission('admin:dashboards'))]):
    return follow_up(crm_id,principal,True)


@router.delete('/{crm_id}/follow-up')
def reopen(crm_id:int,principal:Annotated[Principal,Depends(require_permission('admin:dashboards'))]):
    return follow_up(crm_id,principal,False)


@router.get('/{crm_id}/activity')
def activities(crm_id:int):
    with unit_of_work() as db:
        rows=db.scalars(select(CRMActivity).where(CRMActivity.crmId==crm_id).order_by(CRMActivity.createdAt.desc())).all()
        return [{key:value for key,value in record(row).items() if key in ('id','type','message','actorEmail','createdAt')} for row in rows]


@router.get('/{crm_id}/proof')
def proof(crm_id:int):
    with unit_of_work() as db:
        value=db.get(CRM,crm_id)
        key=managed_key(value.proofOfPayment) if value and value.proofOfPayment else None
        if not key: raise HTTPException(404,'Proof of payment not found')
    url=s3_client().generate_presigned_url('get_object',Params={'Bucket':get_settings().aws_s3_bucket,'Key':key},ExpiresIn=3600)
    return RedirectResponse(url,status_code=302)
