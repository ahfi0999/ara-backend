import secrets
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from .auth import Principal, require_permission
from .config import get_settings
from .models import CRM, Enrollment, TrainingProgram, User
from .trainee_access import six_months
from .orm import unit_of_work
from .crm import activity
from .identity_admin import management_get, management_list, management_write
from .user_admin import roles_list, sync_role

router=APIRouter(prefix='/api/lms/crm',tags=['LMS CRM'])


class OnboardBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    trainingBatchId:int | None=Field(gt=0)


@router.post('/{crm_id}/onboard')
def onboard(crm_id:int,body:OnboardBody,principal:Annotated[Principal,Depends(require_permission('admin:dashboards'))]):
    role=next((r for r in roles_list() if r['name']=='trainee'),None)
    if role is None: raise HTTPException(503,'Trainee role is not configured')
    with unit_of_work() as db:
        initial=db.get(CRM,crm_id)
        if initial is None: raise HTTPException(404,'CRM record not found')
        email=initial.email.strip().lower()
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:email,0))'),{'email':email})
        value=db.scalar(select(CRM).where(CRM.id==crm_id).with_for_update().execution_options(populate_existing=True))
        if value is None or value.email.strip().lower()!=email:
            raise HTTPException(409,'CRM record changed. Refresh and retry.')
        if value.status=='DROPPED': raise HTTPException(409,'Update the dropped CRM record before enrolling')
        program=db.scalar(select(TrainingProgram).where(TrainingProgram.id==value.trainingProgramId).with_for_update())
        if program is None or program.archived: raise HTTPException(409,'This training program is unavailable or archived')
        matches=management_get('users-by-email',{'email':email})
        if len(matches)>1: raise HTTPException(409,'Multiple accounts use this email. Resolve them in Users & Roles first.')
        account=matches[0] if matches else None
        if body.trainingBatchId is not None:
            batch=db.execute(text('SELECT * FROM "TrainingBatch" WHERE id=:id FOR UPDATE'),{'id':body.trainingBatchId}).mappings().first()
            if not batch or batch['trainingProgramId']!=program.id or batch['status'] not in ('UPCOMING','RUNNING'):
                raise HTTPException(409,'Choose an upcoming or running batch for this training program')
            seats=db.scalar(text('''SELECT count(*) FROM "Enrollment" WHERE "trainingBatchId"=:id AND status='ACTIVE'
                AND (CAST(:user_id AS text) IS NULL OR "userId"!=:user_id)'''),{'id':batch['id'],'user_id':account.get('user_id') if account else None})
            if seats>=batch['capacity']: raise HTTPException(409,'This training batch is full')
        if not account:
            try:
                account=management_write('POST','users',{'email':email,'name':f'{value.firstName} {value.lastName}',
                    'connection':get_settings().auth0_db_connection_name,'password':secrets.token_urlsafe(32)+'Aa1!','email_verified':False})
            except HTTPException as exc:
                if exc.status_code!=409: raise
                matches=management_get('users-by-email',{'email':email})
                if len(matches)!=1: raise HTTPException(409,'Account creation conflicted. Check Users & Roles, then retry.')
                account=matches[0]
        user_id=account.get('user_id')
        if not user_id or account.get('blocked'): raise HTTPException(409,'Account is missing or blocked. Check Users & Roles.')
        if value.userId and value.userId!=user_id: raise HTTPException(409,'CRM is linked to a different account')
        path='users/'+quote(user_id,safe='')+'/roles'
        current=management_list(path)
        if any(r.get('name') in ('admin','trainer','reporter') for r in current):
            raise HTTPException(409,'This email belongs to a staff account. Use a separate trainee email.')
        enrollment=db.scalar(select(Enrollment).where(Enrollment.userId==user_id,Enrollment.trainingProgramId==program.id))
        if enrollment:
            if enrollment.status in ('EXPIRED','CANCELLED') or (enrollment.expiresAt and enrollment.expiresAt<=datetime.now(timezone.utc).replace(tzinfo=None)):
                raise HTTPException(409,'Existing enrollment is inactive. Manage its access before linking CRM.')
            if enrollment.trainingBatchId!=body.trainingBatchId:
                raise HTTPException(409,'An enrollment already exists with a different batch. Select its current batch or manage enrollment first.')
        if not any(r['id']==role['id'] for r in current):
            management_write('POST',path,{'roles':[role['id']]})
        sync_role(db,user_id,{'name':account.get('name') or f'{value.firstName} {value.lastName}', 'email':account.get('email') or email},'trainee')
        trainee_id=db.get(User,user_id).traineeId
        if enrollment is None:
            enrollment=Enrollment(userId=user_id,trainingProgramId=program.id,trainingBatchId=body.trainingBatchId,
                enrolledBy=principal.subject,expiresAt=six_months(datetime.now(timezone.utc).replace(tzinfo=None)))
            db.add(enrollment)
            db.flush()
        if user_id not in (program.users or []): program.users=[*(program.users or []),user_id]
        if value.userId!=user_id or value.enrollmentId!=enrollment.id:
            value.userId=user_id
            value.enrollmentId=enrollment.id
            if value.status=='LEAD': value.status='ENROLLED'
            activity(db,value,principal,'LMS_LINKED',f'Linked {trainee_id} to enrollment {enrollment.id}')
        return {'traineeId':trainee_id,'enrollmentStatus':enrollment.status,
            'message':'Account linked and enrolled. New users can set their password using Forgot password on the sign-in page. Existing passwords are unchanged.'}
