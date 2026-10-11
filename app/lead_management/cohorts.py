from datetime import date, time
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin
from .catalog import rows

router = APIRouter(prefix='/api/lead-management/cohorts', tags=['Lead Management cohorts'])
SELECT = Path(__file__).with_name('cohort_select.sql').read_text(encoding='utf-8')
DAYS = ['mon','tue','wed','thu','fri','sat','sun']
Weekday = Literal['mon','tue','wed','thu','fri','sat','sun']


class CohortPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    # Existing edit forms resend this immutable field; the legacy PATCH ignored it.
    courseId: UUID | None = None
    name: str | None = Field(default=None, min_length=1, max_length=500)
    code: str | None = Field(default=None, max_length=200)
    slot: Literal['morning','afternoon','evening'] | None = None
    startDate: date | None = None
    endDate: date | None = None
    seats: int | None = Field(default=None, ge=0, le=2147483647)
    status: Literal['upcoming','running','completed','cancelled'] | None = None
    enabled: bool | None = Field(default=None, strict=True)
    trainerId: UUID | None = None
    coTrainerId: UUID | None = None
    daysOfWeek: list[Weekday] | None = Field(default=None, max_length=7)
    startTime: str | None = Field(default=None, pattern=r'^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$')
    endTime: str | None = Field(default=None, pattern=r'^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$')
    timeLabel: str | None = Field(default=None, max_length=500)
    schedule: str | None = Field(default=None, max_length=500)

    @field_validator('code','slot','startDate','endDate','seats','trainerId','coTrainerId','startTime','endTime','timeLabel','schedule', mode='before')
    @classmethod
    def blank_nullable(cls, value):
        return None if value == '' else value

    @field_validator('name','status','enabled')
    @classmethod
    def nonnull(cls, value):
        if value is None:
            raise ValueError('This field cannot be null')
        return value


class CohortCreate(CohortPatch):
    name: str = Field(min_length=1, max_length=500)
    courseId: UUID
    status: Literal['upcoming','running','completed','cancelled'] = 'upcoming'
    enabled: bool = Field(default=True, strict=True)


MAPPING = dict(courseId='course_id',startDate='start_date',endDate='end_date',trainerId='trainer_id',
    coTrainerId='co_trainer_id',daysOfWeek='days_of_week',startTime='start_time',endTime='end_time',timeLabel='time_label')


@router.get('')
def cohorts(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'cohorts': rows(session, SELECT+' WHERE c.tenant_id=:tenant ORDER BY c.enabled DESC,co.name NULLS LAST,c.start_date NULLS LAST,c.name',user.tenant_id)}


def save(body, user, cohort_id=None):
    data = body.model_dump(exclude_unset=cohort_id is not None)
    if cohort_id is not None:
        data.pop('courseId',None)
    columns = {MAPPING.get(k,k):v for k,v in data.items()}
    if not columns:
        raise HTTPException(400, 'No fields to update')
    params = dict(tenant=user.tenant_id,id=cohort_id)
    try:
        with tenant_session(user.tenant_id) as session:
            existing = {}
            if cohort_id:
                existing = session.execute(text('SELECT * FROM cohort WHERE tenant_id=:tenant AND id=:id FOR UPDATE'),params).mappings().first()
                if not existing:
                    raise HTTPException(404,'Cohort not found')
            elif not session.execute(text('SELECT id FROM course WHERE tenant_id=:tenant AND id=:course FOR SHARE'),dict(tenant=user.tenant_id,course=columns['course_id'])).first():
                raise HTTPException(404,'Course not found')
            for field in ('trainer_id','co_trainer_id'):
                if columns.get(field) is not None:
                    # The editor reads party IDs and pickers send app_user IDs. Accept either
                    # only when it resolves to an internal user in this same tenant.
                    person = session.execute(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND (id=:person OR party_id=:person) FOR SHARE'),dict(tenant=user.tenant_id,person=columns[field])).first()
                    if not person:
                        raise HTTPException(404,'Trainer not found')
                    columns[field]=person.party_id
            for field in ('start_time','end_time'):
                if columns.get(field):
                    columns[field]=time.fromisoformat(columns[field])
            if columns.get('days_of_week'):
                columns['days_of_week']=sorted(set(columns['days_of_week']),key=DAYS.index)
            merged={**existing,**columns}
            if merged.get('trainer_id') and merged.get('trainer_id')==merged.get('co_trainer_id'):
                raise HTTPException(422,'Trainer and co-trainer must differ')
            start,end=merged.get('start_time'),merged.get('end_time')
            if start and end and end<=start:
                raise HTTPException(422,'End time must be after start time')
            if merged.get('days_of_week') and (not start or not end):
                raise HTTPException(422,'Start and end times are required for a weekly schedule')
            if merged.get('start_date') and merged.get('end_date') and merged['end_date']<merged['start_date']:
                raise HTTPException(422,'End date must not precede start date')
            if 'timeLabel' not in body.model_fields_set and ('start_time' in columns or 'end_time' in columns):
                columns['time_label']=f'{start:%H:%M} – {end:%H:%M}' if start and end else None
            if 'schedule' not in body.model_fields_set and 'days_of_week' in columns:
                columns['schedule']=' · '.join(d.title() for d in columns['days_of_week']) if columns['days_of_week'] else None
            params.update(columns)
            if cohort_id is None:
                names=','.join(columns)
                binds=','.join(':'+k for k in columns)
                cohort_id=session.execute(text(f'INSERT INTO cohort (tenant_id,{names}) VALUES (:tenant,{binds}) RETURNING id'),params).scalar_one()
                params['id']=cohort_id
            else:
                sets=','.join(f'{k}=:{k}' for k in columns)
                session.execute(text(f'UPDATE cohort SET {sets} WHERE tenant_id=:tenant AND id=:id'),params)
            return {'cohort':rows(session,SELECT+' WHERE c.tenant_id=:tenant AND c.id=:id',user.tenant_id,id=cohort_id)[0]}
    except IntegrityError:
        raise HTTPException(409,'Cohort conflicts with an existing record') from None


@router.post('',status_code=201)
def create(body:CohortCreate,user:LeadAdmin):
    return save(body,user)


@router.patch('/{cohort_id}')
def update(cohort_id:UUID,body:CohortPatch,user:LeadAdmin):
    return save(body,user,cohort_id)
