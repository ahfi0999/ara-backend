"""Expand assigned cohort schedules in India Standard Time for the CRM calendar."""
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party

router=APIRouter(prefix='/api/lead-management/batches',tags=['Lead Management batch sessions'])
SELECT=Path(__file__).with_name('batch_sessions.sql').read_text(encoding='utf-8')
IST=timezone(timedelta(hours=5,minutes=30))
WEEKDAYS=['mon','tue','wed','thu','fri','sat','sun']


def expand_sessions(cohorts, party, start, end):
    sessions=[]
    for cohort in cohorts:
        lower=max(start,cohort['startDate'] or start)
        upper=min(end,cohort['endDate'] or end)
        days={day.lower() for day in cohort['daysOfWeek'] or []}
        current=lower
        def iso(day,clock):
            value=datetime.combine(day,time.fromisoformat(clock),tzinfo=IST)
            return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        while current<=upper:
            if WEEKDAYS[current.weekday()] in days:
                sessions.append({'cohortId':cohort['id'],'title':cohort['name'],'courseName':cohort['courseName'],
                    'startAt':iso(current,cohort['startTime']),'endAt':iso(current,cohort['endTime']),
                    'isTrainer':str(cohort['trainerId'])==str(party),'isCoTrainer':str(cohort['coTrainerId'])==str(party),
                    'trainerName':cohort['trainerName'],'coTrainerName':cohort['coTrainerName'],'location':cohort['courseName']})
            current+=timedelta(days=1)
    return sorted(sessions,key=lambda row:row['startAt'])


@router.get('/sessions')
def batch_sessions(user:LeadAdmin,from_date:date=Query(alias='from'),to:date=Query()):
    if to<from_date or (to-from_date).days>366:
        raise HTTPException(422,'Provide a date range of at most one year')
    with tenant_session(user.tenant_id) as session:
        party=user_party(session,user)
        cohorts=session.execute(text(SELECT),{'tenant':user.tenant_id,'party':party,'from_date':from_date,'to_date':to}).mappings().all()
        return {'sessions':expand_sessions(cohorts,party,from_date,to)}
