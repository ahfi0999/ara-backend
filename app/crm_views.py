import csv
import io
import math
from datetime import datetime,timedelta,timezone
from typing import Annotated
from fastapi import APIRouter,Depends,Query
from fastapi.responses import Response
from sqlalchemy import select,func,or_,text
from .auth import require_permission
from .models import CRM,CRMActivity,Enrollment,TrainingProgram,User,record
from .orm import unit_of_work
from .crm import crm_record
from .identity_admin import management_list

router=APIRouter(prefix='/api/lms/crm',tags=['LMS CRM'],dependencies=[Depends(require_permission('admin:dashboards'))])
STATUSES=('LEAD','ENROLLED','ACTIVE','COMPLETED','DROPPED')


def sync_enrollments(db):
    db.execute(text('SELECT pg_advisory_xact_lock(70819002)'))
    rows=db.execute(select(Enrollment,User,TrainingProgram.title).join(User,User.id==Enrollment.userId)
        .join(TrainingProgram,TrainingProgram.id==Enrollment.trainingProgramId)).all()
    for enrollment,user,title in rows:
        exists=db.scalar(select(CRM.id).where(func.lower(CRM.email)==user.email.lower(),CRM.trainingProgramId==enrollment.trainingProgramId).limit(1))
        if exists: continue
        parts=(user.name or user.email.split('@')[0]).strip().split()
        status='COMPLETED' if enrollment.status=='COMPLETED' else 'DROPPED' if enrollment.status in ('CANCELLED','EXPIRED') else 'ACTIVE'
        db.add(CRM(firstName=parts[0] if parts else 'Trainee',lastName=' '.join(parts[1:]) or 'Unknown',phoneNumber='Not provided',
            userId=user.id,enrollmentId=enrollment.id,
            email=user.email,totalFee=0,paid=0,due=0,trainingProgramId=enrollment.trainingProgramId,assignedTrainer='Unassigned',
            status=status,notes=f'Imported from {title} enrollment'))
        db.flush()


def trainers():
    role=next((r for r in management_list('roles',{'name_filter':'trainer'}) if r.get('name')=='trainer'),None)
    if not role:return []
    labels=set()
    for user in management_list('roles/'+role['id']+'/users'):
        if not user.get('user_id') or user.get('blocked'):continue
        name,email=user.get('name'),user.get('email')
        label=f'{name} ({email})' if name and email and name!=email else email or name or user['user_id']
        labels.add(label[:200])
    return [{'value':label,'label':label} for label in sorted(labels,key=str.casefold)]


def boundaries():
    today=datetime.now().astimezone().replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    return today,today+timedelta(days=1)


def filters(search,payment_status,status,follow_up):
    today,tomorrow=boundaries()
    search=search.strip()
    payment_status=payment_status if payment_status in ('all','outstanding','paid','overdue') else 'all'
    status=status if status in STATUSES else 'all'
    follow_up=follow_up if follow_up in ('due','upcoming','pending','completed') else 'all'
    result=[]
    if search:result.append(or_(*(c.icontains(search,autoescape=True) for c in (CRM.firstName,CRM.lastName,CRM.email,CRM.phoneNumber))))
    if payment_status=='paid':result.append(CRM.due<=0)
    if payment_status in ('outstanding','overdue'):result.append(CRM.due>0)
    if payment_status=='overdue':result.append(CRM.dueDate<today)
    if status!='all':result.append(CRM.status==status)
    if follow_up in ('due','upcoming','pending'):result.append(CRM.followUpCompletedAt.is_(None))
    if follow_up=='due':result.append(CRM.followUpDate<tomorrow)
    if follow_up=='upcoming':result.append(CRM.followUpDate>=tomorrow)
    if follow_up=='pending':result.append(CRM.followUpDate.is_not(None))
    if follow_up=='completed':result.append(CRM.followUpCompletedAt.is_not(None))
    return result,dict(search=search,paymentFilter=payment_status,statusFilter=status,followUpFilter=follow_up)


@router.get('/overview')
def overview(page:Annotated[int,Query(ge=1)]=1,search:Annotated[str,Query(max_length=200)]='',paymentStatus:str='all',status:str='all',followUp:str='all'):
    where,selected=filters(search,paymentStatus,status,followUp)
    trainer_options=trainers()
    today,tomorrow=boundaries()
    with unit_of_work() as db:
        sync_enrollments(db)
        count=lambda *conditions:db.scalar(select(func.count()).select_from(CRM).where(*conditions))
        total=count(*where)
        total_pages=max(1,math.ceil(total/25))
        page=min(page,total_pages)
        aggregate=db.execute(select(func.coalesce(func.sum(CRM.totalFee),0),func.coalesce(func.sum(CRM.paid),0),func.coalesce(func.sum(CRM.due),0))).one()
        latest=select(func.max(CRMActivity.createdAt)).where(CRMActivity.crmId==CRM.id).correlate(CRM).scalar_subquery()
        rows=db.execute(select(CRM,TrainingProgram.title,User.traineeId,Enrollment.status,Enrollment.trainingBatchId,latest)
            .join(TrainingProgram,TrainingProgram.id==CRM.trainingProgramId).outerjoin(User,User.id==CRM.userId)
            .outerjoin(Enrollment,Enrollment.id==CRM.enrollmentId).where(*where).order_by(CRM.updatedAt.desc())
            .offset((page-1)*25).limit(25)).all()
        records=[]
        for crm,title,trainee_id,enrollment_status,batch_id,last_activity in rows:
            value=crm_record(crm)
            value.update(trainingProgramTitle=title,traineeId=trainee_id,enrollmentStatus=enrollment_status,
                trainingBatchId=batch_id,lastActivityAt=last_activity.replace(tzinfo=timezone.utc) if last_activity else None,
                proofOfPayment=bool(crm.proofOfPayment))
            records.append(value)
        programs=db.execute(select(TrainingProgram.id,TrainingProgram.title).where(TrainingProgram.archived.is_(False)).order_by(TrainingProgram.title)).mappings().all()
        return dict(records=records,trainingPrograms=[dict(p) for p in programs],trainers=trainer_options,
            metrics=dict(totalFee=float(aggregate[0]),paid=float(aggregate[1]),outstanding=float(aggregate[2]),
                overdue=count(CRM.due>0,CRM.dueDate<today),statusCounts={s:count(CRM.status==s) for s in STATUSES},
                followUpDue=count(CRM.followUpDate<tomorrow,CRM.followUpCompletedAt.is_(None)),
                followUpUpcoming=count(CRM.followUpDate>=tomorrow,CRM.followUpCompletedAt.is_(None)),
                followUpCompleted=count(CRM.followUpCompletedAt.is_not(None))),
            pagination=dict(page=page,pageSize=25,total=total,totalPages=total_pages),filters=selected)


@router.get('/export')
def export(search:Annotated[str,Query(max_length=200)]='',paymentStatus:str='all',status:str='all',followUp:str='all'):
    where,_=filters(search,paymentStatus,status,followUp)
    output=io.StringIO(newline='')
    output.write('\ufeff')
    writer=csv.writer(output,quoting=csv.QUOTE_ALL)
    writer.writerow(['First name','Last name','Email','Phone','Training program','Assigned trainer','Status','Total fee','Paid','Due','Due date','Follow-up date','Notes'])
    with unit_of_work() as db:
        rows=db.execute(select(CRM,TrainingProgram.title).join(TrainingProgram,TrainingProgram.id==CRM.trainingProgramId)
            .where(*where).order_by(CRM.updatedAt.desc())).all()
        for row,title in rows:
            values=[row.firstName,row.lastName,row.email,row.phoneNumber,title,row.assignedTrainer,row.status,
                format(row.totalFee,'.2f'),format(row.paid,'.2f'),format(row.due,'.2f'),
                row.dueDate.date().isoformat() if row.dueDate else '',row.followUpDate.date().isoformat() if row.followUpDate else '',row.notes or '']
            writer.writerow(["'"+s if s.startswith(('=','+','-','@','\t','\r')) else s for s in values])
    return Response(output.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="crm-export.csv"'})
