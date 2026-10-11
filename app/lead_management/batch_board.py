"""Batch operations, persisted sessions and tenant-scoped attendance."""
import json
from datetime import date, datetime, timedelta, timezone
from math import ceil, floor
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .batch_sessions import WEEKDAYS

router=APIRouter(prefix='/api/lead-management/batches',tags=['Lead Management batch board'])
QUERIES=json.loads(Path(__file__).with_name('batch_board_queries.json').read_text(encoding='utf-8'))


def percent(part,whole):
    return floor(part/whole*100+.5) if whole else None


def under_enrolled(row):
    return bool(row['seats'] and row['seats']>0 and row['activeCount']<ceil(.6*row['seats']))


@router.get('/board')
def board(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        batches=[dict(row) for row in session.execute(text(QUERIES['board']),{'tenant':user.tenant_id}).mappings()]
    for row in batches:
        row.update(coveragePct=percent(row['recordedToDate'],row['expectedToDate']),
            attendancePct=percent(row['attPresent'],row['attExpected']),
            behindSchedule=row['expectedToDate']>row['deliveredToDate'],
            staffed=row['trainerId'] is not None,underEnrolled=under_enrolled(row))
    return {'batches':batches}


@router.get('/summary')
def summary(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(QUERIES['summary']),{'tenant':user.tenant_id}).mappings().all()
    active=sum(row['activeCount'] for row in rows)
    seats=sum(row['seats'] or 0 for row in rows)
    coverage=[row['recordedToDate']/row['expectedToDate']*100 for row in rows if row['expectedToDate']]
    attendance=[row['attPresent']/row['attExpected']*100 for row in rows if row['attExpected']]
    return {'summary':dict(totalBatches=len(rows),running=sum(row['status']=='running' for row in rows),
        upcoming=sum(row['status']=='upcoming' for row in rows),unstaffed=sum(row['unstaffed'] for row in rows),
        underEnrolled=sum(under_enrolled(row) for row in rows),totalActive=active,totalSeats=seats,
        fillPct=percent(active,seats),avgCoveragePct=floor(sum(coverage)/len(coverage)+.5) if coverage else None,
        avgAttendancePct=floor(sum(attendance)/len(attendance)+.5) if attendance else None)}


@router.get('/board-sessions')
def calendar(user:LeadAdmin,from_date:date=Query(alias='from'),to:date=Query()):
    if to<from_date or (to-from_date).days>3660:
        raise HTTPException(422,'Provide a valid date range of at most ten years')
    with tenant_session(user.tenant_id) as session:
        return {'sessions':session.execute(text(QUERIES['calendar']),dict(tenant=user.tenant_id,from_date=from_date,to_date=to)).mappings().all()}


@router.get('/{cohort_id}/detail')
def detail(cohort_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text(QUERIES['detail']),dict(tenant=user.tenant_id,id=cohort_id)).mappings().first()
    if not row:raise HTTPException(404,'Batch not found')
    behind=max(0,row['expectedToDate']-row['deliveredToDate'])
    missing=row['sessionsNoRecording']
    staffed=row['trainerId'] is not None
    parts=[]
    if not staffed:parts.append('No trainer assigned')
    parts.append(f"{row['activeCount']} learner"+('' if row['activeCount']==1 else 's'))
    if row['status']=='running' and row['startDate']:parts.append('Ongoing since '+row['startDate'].strftime('%d %b'))
    if missing:parts.append(f"{missing} session"+('' if missing==1 else 's')+' have no recording')
    if behind:parts.append(f"Coverage {behind} session"+('' if behind==1 else 's')+' behind plan')
    action='On track — keep it up.'
    if not staffed:action='Assign a trainer today.'
    elif missing:action=f"Publish {missing} missing recording"+('' if missing==1 else 's')+'.'
    elif behind:action=f"Catch up on {behind} session"+('' if behind==1 else 's')+'.'
    keys=('id','code','name','courseName','stackName','programName','status','trainerId','trainerName',
        'coTrainerId','coTrainerName','slot','timeLabel','schedule','startDate','endDate','seats','activeCount',
        'movedOut','atRisk','sessionsTotal','sessionsDelivered','sessionsNoRecording')
    result={key:row[key] for key in keys}
    result.update(staffed=staffed,behindSessions=behind,timezone='Asia/Kolkata',nba={'text':' · '.join(parts),'action':action},
        coveragePct=percent(row['recordedToDate'],row['expectedToDate']),attendancePct=percent(row['attPresent'],row['attExpected']),
        recordingSlaPct=percent(row['sessionsDelivered']-row['slaBreachCount'],row['sessionsDelivered']))
    return {'detail':result}


class MaterializeBody(BaseModel):
    model_config=ConfigDict(extra='forbid',populate_by_name=True)
    from_date:date|None=Field(default=None,alias='from')
    to:date|None=None


def scheduled_dates(row,body):
    days={day.lower() for day in row['days_of_week'] or []}
    if not days:raise HTTPException(400,'Batch has no weekly schedule (days_of_week)')
    anchor=body.from_date or row['start_date']
    if anchor is None:raise HTTPException(400,'Batch has no start date — set one or pass from')
    horizon=row['end_date'] or body.to or (anchor+timedelta(days=120))
    lower=max(anchor,row['start_date']) if row['start_date'] else anchor
    upper=min(horizon,body.to) if body.to else horizon
    if (upper-lower).days>3660:raise HTTPException(422,'Generate at most ten years of sessions at a time')
    return [lower+timedelta(days=offset) for offset in range((upper-lower).days+1)
        if WEEKDAYS[(lower+timedelta(days=offset)).weekday()] in days]


@router.post('/{cohort_id}/sessions/materialize')
def materialize(cohort_id:UUID,body:MaterializeBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('SELECT * FROM cohort WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),dict(tenant=user.tenant_id,id=cohort_id)).mappings().first()
        if not row:raise HTTPException(404,'Batch not found')
        dates=scheduled_dates(row,body)
        created=0
        for day in dates:
            identifier=session.scalar(text("""INSERT INTO batch_session(tenant_id,cohort_id,session_date,start_time,end_time,status)
                VALUES (:tenant,:cohort,:day,:start,:end,'planned') ON CONFLICT(cohort_id,session_date) DO NOTHING RETURNING id"""),
                dict(tenant=user.tenant_id,cohort=cohort_id,day=day,start=row['start_time'],end=row['end_time']))
            created+=identifier is not None
        return {'created':created}


@router.get('/{cohort_id}/sessions')
def sessions(cohort_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'sessions':session.execute(text(QUERIES['sessions']),dict(tenant=user.tenant_id,id=cohort_id)).mappings().all()}


class SessionPatch(BaseModel):
    model_config=ConfigDict(extra='forbid')
    status:Literal['planned','delivered','cancelled']|None=None
    recordingUrl:str|None=Field(default=None,max_length=6500000)
    recordingPublishedAt:StrictBool|datetime|None=None
    notes:str|None=Field(default=None,max_length=200000)

    @field_validator('status')
    @classmethod
    def status_not_null(cls,value):
        if value is None:raise ValueError('Status cannot be null')
        return value

    @field_validator('recordingPublishedAt',mode='before')
    @classmethod
    def publication_time(cls,value):
        if value is None or isinstance(value,bool):return value
        if not isinstance(value,(str,datetime)):raise ValueError('Provide an ISO timestamp, boolean or null')
        if isinstance(value,str):value=datetime.fromisoformat(value.replace('Z','+00:00'))
        if value.tzinfo is None:raise ValueError('Timestamp requires a timezone')
        return value


@router.patch('/sessions/{session_id}')
def edit_session(session_id:UUID,body:SessionPatch,user:LeadAdmin):
    fields=body.model_dump(exclude_unset=True)
    if not fields:raise HTTPException(400,'No fields to update')
    columns={'status':'status','recordingUrl':'recording_url','recordingPublishedAt':'recording_published_at','notes':'notes'}
    if 'recordingPublishedAt' in fields:
        value=fields['recordingPublishedAt']
        fields['recordingPublishedAt']=datetime.now(timezone.utc) if value is True else None if value is False else value
    for key in ('recordingUrl','notes'):
        if key in fields:fields[key]=(fields[key].strip() if key=='recordingUrl' and fields[key] else fields[key]) or None
    sets=','.join(f'{columns[key]}=:{key}' for key in fields)
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text(f'''UPDATE batch_session SET {sets},updated_at=now() WHERE tenant_id=:tenant AND id=:id
            RETURNING id,status,recording_url AS "recordingUrl",recording_published_at AS "recordingPublishedAt",notes'''),
            dict(tenant=user.tenant_id,id=session_id,**fields)).mappings().first()
        if not row:raise HTTPException(404,'Session not found')
        return {'session':dict(row)}


def session_cohort(session,user,session_id,lock=False):
    cohort=session.scalar(text('SELECT cohort_id FROM batch_session WHERE tenant_id=:tenant AND id=:id'+(' FOR UPDATE' if lock else '')),
        dict(tenant=user.tenant_id,id=session_id))
    if not cohort:raise HTTPException(404,'Session not found')
    return cohort


@router.get('/sessions/{session_id}/attendance')
def attendance(session_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        cohort=session_cohort(session,user,session_id)
        return {'roster':session.execute(text(QUERIES['roster']),dict(tenant=user.tenant_id,sid=session_id,cohort=cohort)).mappings().all()}


class Mark(BaseModel):
    model_config=ConfigDict(extra='forbid')
    partyId:UUID
    status:Literal['present','absent','late','excused']


class AttendanceBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    marks:list[Mark]=Field(max_length=2000)

    @field_validator('marks')
    @classmethod
    def unique_learners(cls,marks):
        if len({mark.partyId for mark in marks})!=len(marks):raise ValueError('Duplicate learner marks')
        return marks


@router.put('/sessions/{session_id}/attendance')
def mark_attendance(session_id:UUID,body:AttendanceBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        cohort=session_cohort(session,user,session_id,lock=True)
        actor=user_party(session,user)
        # Lock the active roster so assignment changes cannot race the write.
        roster={row['party_id'] for row in session.execute(text("SELECT party_id FROM batch_assignment WHERE tenant_id=:tenant AND cohort_id=:cohort AND status='active' FOR SHARE"),dict(tenant=user.tenant_id,cohort=cohort)).mappings()}
        if any(mark.partyId not in roster for mark in body.marks):raise HTTPException(422,'Attendance can only be marked for active learners in this batch')
        for mark in body.marks:
            session.execute(text('''INSERT INTO attendance(tenant_id,batch_session_id,party_id,status,marked_by)
                VALUES (:tenant,:sid,:party,:status,:actor) ON CONFLICT(batch_session_id,party_id)
                DO UPDATE SET status=EXCLUDED.status,marked_by=EXCLUDED.marked_by,marked_at=now()'''),
                dict(tenant=user.tenant_id,sid=session_id,party=mark.partyId,status=mark.status,actor=actor))
        return {'saved':len(body.marks)}
