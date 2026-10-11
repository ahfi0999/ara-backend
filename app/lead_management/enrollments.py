"""Enrollment board, fee ledger, finance verification and learner conversion."""
import json
from datetime import datetime,timedelta,timezone
from decimal import Decimal,ROUND_HALF_UP
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter,HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .learner_assignments import lock_party,log
from .learner_fees import FeePatch,SELECT as FEE_SELECT,update_enrolment_fee
from .views import user_party

router=APIRouter(prefix='/api/lead-management/enrollments',tags=['Lead Management enrollments'])
QUERIES=json.loads(Path(__file__).with_name('enrollment_queries.json').read_text(encoding='utf-8'))
IST=timezone(timedelta(hours=5,minutes=30))


def today():
    return datetime.now(IST).date()


def amount(value):
    return Decimal(str(value or 0))


def money_string(value):
    value=format(value,'f')
    return value.rstrip('0').rstrip('.') if '.' in value else value


def fee_due(quoted,paid):
    return None if quoted is None else money_string(max(Decimal(0),amount(quoted)-amount(paid)))


def percentage(part,whole):
    return int((part/whole*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP)) if whole>0 else 0


def payment_health(quoted,paid,due,on_date=None):
    quoted,paid=amount(quoted),amount(paid)
    if quoted>0 and paid>=quoted:
        return 'paid_in_full'
    if not due:
        return 'on_track'
    days=(due-(on_date or today())).days
    if days<0:
        return 'critical' if quoted<=0 or paid/quoted<Decimal('.2') else 'overdue'
    return 'due_soon' if days<=7 else 'on_track'


def resolve(session,user,reference,*,lock=False):
    try:value,column=str(UUID(reference)),'id'
    except ValueError:value,column=reference,'number'
    params={'tenant':user.tenant_id,'value':value}
    row=session.execute(text(f'SELECT * FROM enrolment WHERE tenant_id=:tenant AND {column}=:value LIMIT 1'),params).mappings().first()
    if not row:
        raise HTTPException(404,'Enrollment not found')
    if lock:
        lock_party(session,user,row['party_id'])
        row=session.execute(text('SELECT * FROM enrolment WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),{'tenant':user.tenant_id,'id':row['id']}).mappings().first()
        if not row:
            raise HTTPException(404,'Enrollment not found')
    return row


@router.get('')
def list_enrollments(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=[dict(row) for row in session.execute(text(QUERIES['list']),{'tenant':user.tenant_id}).mappings()]
    for row in rows:
        row['courseModules']=row['courseModules'] or []
        row['feeDue']=fee_due(row['feeQuoted'],row['feePaid'])
        row['paidPct']=percentage(amount(row['feePaid']),amount(row['feeQuoted'])) if amount(row['feeQuoted'])>0 else None
        row['statusLabel']='In Training' if row['status']=='active' and row['activeBatches']>0 else 'Batched' if row['status']=='active' and row['totalBatches']>0 else row['status'].replace('_',' ').capitalize()
        row['paymentHealth']=payment_health(row['feeQuoted'],row['feePaid'],row['dueDate'])
    return {'enrollments':rows}


@router.get('/summary')
def summary(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(QUERIES['summary']),{'tenant':user.tenant_id}).mappings().all()
    totals={key:Decimal(0) for key in ['contractedTotal','collectedTotal','outstandingTotal','overdueTotal','dueSoonTotal']}
    counts={'overdueCount':0,'dueSoonCount':0}
    for row in rows:
        quoted,paid=amount(row['feeQuoted']),amount(row['feePaid'])
        due=max(Decimal(0),quoted-paid)
        totals['contractedTotal']+=quoted;totals['collectedTotal']+=paid;totals['outstandingTotal']+=due
        if due>0 and row['dueDate']:
            days=(row['dueDate']-today()).days
            bucket='overdue' if days<0 else 'dueSoon' if days<=7 else None
            if bucket:
                totals[bucket+'Total']+=due;counts[bucket+'Count']+=1
    return {'summary':{**{key:float(value) for key,value in totals.items()},**counts,
                       'collectedPct':percentage(totals['collectedTotal'],totals['contractedTotal'])}}


@router.get('/{reference}')
def enrollment_record(reference:str,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        enrollment=resolve(session,user,reference)
        params={'tenant':user.tenant_id,'party':enrollment['party_id'],'program':enrollment['program_id'],'verified_by':enrollment['payment_verified_by']}
        def query(key):return [dict(row) for row in session.execute(text(QUERIES[key]),params).mappings()]
        parties=query('partyR')
        if not parties:
            raise HTTPException(404,'Enrollment not found')
        party=parties[0];origin=query('originLead')
        fields={'id':'id','number':'number','status':'status','feeQuoted':'fee_quoted','feePaid':'fee_paid','dueDate':'due_date',
                'paymentStatus':'payment_status','paymentProofUrl':'payment_proof_url','paymentProofs':'payment_proofs','feeNotes':'fee_notes','paymentVerifiedAt':'payment_verified_at'}
        result={key:str(enrollment[column]) if isinstance(enrollment[column],Decimal) else enrollment[column] for key,column in fields.items()}
        result['paymentProofs']=result['paymentProofs'] or []
        result.update(feeDue=fee_due(enrollment['fee_quoted'],enrollment['fee_paid']),verifiedByName=party['verifiedByName'],
                      paymentHealth=payment_health(enrollment['fee_quoted'],enrollment['fee_paid'],enrollment['due_date']))
        return {'enrolment':result,'party':{key:party[key] for key in ['id','name','email','phone','city','attributes','role']},
                'programName':party['programName'],'programId':party['programId'],'timeline':query('timeline'),'originLead':origin[0] if origin else None}


@router.post('/{reference}/verify-payment')
def verify_payment(reference:str,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference,lock=True)
        result=session.execute(text('''UPDATE enrolment SET payment_verified_at=NOW(),payment_verified_by=:actor
            WHERE tenant_id=:tenant AND id=:id RETURNING id,number,payment_verified_at AS "paymentVerifiedAt"'''),
            {'tenant':user.tenant_id,'id':row['id'],'actor':user_party(session,user)}).mappings().one()
        log(session,user,row['party_id'],'Payment verified','Payment verified — cleared for conversion to learner.',{})
        return {'ok':True,'enrolment':dict(result)}


@router.post('/{reference}/convert')
def convert(reference:str,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference,lock=True)
        params={'tenant':user.tenant_id,'id':row['id'],'party':row['party_id']}
        if session.scalar(text("SELECT 1 FROM party_role WHERE tenant_id=:tenant AND party_id=:party AND role='learner' AND valid_to IS NULL LIMIT 1"),params):
            raise HTTPException(409,'Already a learner')
        if not row['payment_verified_at']:
            return JSONResponse({'detail':'Payment must be verified before converting to a learner.','code':'payment_unverified'},status_code=409)
        session.execute(text("UPDATE party_role SET valid_to=CURRENT_DATE-1 WHERE tenant_id=:tenant AND party_id=:party AND role='enrolled' AND valid_to IS NULL"),params)
        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role,valid_from) VALUES (:tenant,:party,'learner',CURRENT_DATE) ON CONFLICT(party_id,role,valid_from) DO UPDATE SET valid_to=NULL"),params)
        session.execute(text("UPDATE enrolment SET status='active' WHERE tenant_id=:tenant AND id=:id"),params)
        session.execute(text('INSERT INTO learner_profile(party_id,tenant_id) VALUES (:party,:tenant) ON CONFLICT DO NOTHING'),params)
        name=session.scalar(text('SELECT name FROM party WHERE tenant_id=:tenant AND id=:party'),params)
        program=session.scalar(text('SELECT name FROM program WHERE tenant_id=:tenant AND id=:program'),{**params,'program':row['program_id']}) if row['program_id'] else None
        log(session,user,row['party_id'],'Enrolled → Learner',f'Converted {name} to a learner'+(' — '+program if program else '')+'.',{'program':program})
        session.execute(text('''INSERT INTO audit_log(tenant_id,actor_type,actor_party_id,action,target_type,target_id,context)
            VALUES (:tenant,'user',:actor,'enrolled_to_learner','enrolment',:id,CAST(:context AS jsonb))'''),
            {**params,'actor':user_party(session,user),'context':json.dumps({'partyId':str(row['party_id']),'programId':str(row['program_id']) if row['program_id'] else None})})
    return {'ok':True,'partyId':row['party_id']}


@router.patch('/{reference}/fee')
def update_fee(reference:str,body:FeePatch,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=resolve(session,user,reference,lock=True)
        before=session.execute(text('SELECT id,'+FEE_SELECT+' FROM enrolment WHERE tenant_id=:tenant AND id=:id'),{'tenant':user.tenant_id,'id':row['id']}).mappings().one()
        return {'ok':True,'fee':update_enrolment_fee(session,user,row['party_id'],before,body)}
