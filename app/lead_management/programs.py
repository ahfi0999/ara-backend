from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin
from .catalog import check_name, rows

router = APIRouter(prefix='/api/lead-management/programs', tags=['Lead Management programs'])
SELECT = Path(__file__).with_name('program_select.sql').read_text(encoding='utf-8')


class ProgramPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    stackId: UUID | None = None
    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    durationValue: int | None = Field(default=None, gt=0, le=2147483647)
    durationUnit: Literal['weeks', 'months'] | None = None
    enabled: bool | None = Field(default=None, strict=True)
    courseIds: list[UUID] | None = Field(default=None, max_length=1000)

    @field_validator('price', 'durationValue', 'durationUnit', mode='before')
    @classmethod
    def blank_nullable(cls, value):
        return None if value == '' else value

    @field_validator('name', 'stackId', 'enabled')
    @classmethod
    def nonnull(cls, value):
        if value is None:
            raise ValueError('This field cannot be null')
        return value


class ProgramCreate(ProgramPatch):
    name: str = Field(min_length=1, max_length=500)
    stackId: UUID
    enabled: bool = Field(default=True, strict=True)


def detail(session, user, program_id):
    values = rows(session, SELECT + ' WHERE p.tenant_id=:tenant AND p.id=:id', user.tenant_id, id=program_id)
    if not values:
        raise HTTPException(404, 'Program not found')
    return values[0]


@router.get('')
def programs(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return {'programs': rows(session, SELECT + ' WHERE p.tenant_id=:tenant ORDER BY p.enabled DESC,s.name NULLS LAST,p.name', user.tenant_id)}


def save(body, user, program_id=None):
    fields = body.model_dump(exclude_unset=program_id is not None)
    replace_courses = 'courseIds' in fields
    course_ids = list(dict.fromkeys(fields.pop('courseIds', None) or []))
    mapping = {'stackId': 'stack_id', 'durationValue': 'duration_value', 'durationUnit': 'duration_unit'}
    columns = {mapping.get(key, key): value for key, value in fields.items()}
    params = {**columns, 'tenant': user.tenant_id, 'id': program_id}
    try:
        with tenant_session(user.tenant_id) as session:
            existing = None
            if program_id:
                existing = session.execute(text('SELECT duration_value,duration_unit FROM program WHERE tenant_id=:tenant AND id=:id FOR UPDATE'), params).mappings().first()
                if not existing:
                    raise HTTPException(404, 'Program not found')
            duration = columns.get('duration_value', existing['duration_value'] if existing else None)
            unit = columns.get('duration_unit', existing['duration_unit'] if existing else None)
            if (duration is None) != (unit is None):
                raise HTTPException(422, 'Duration value and unit must be set together')
            if columns.get('name'):
                check_name(session, 'program', user.tenant_id, columns['name'], program_id)
            if 'stack_id' in columns and not session.execute(text('SELECT id FROM stack WHERE tenant_id=:tenant AND id=:stack_id FOR SHARE'), params).first():
                raise HTTPException(404, 'Stack not found')
            if replace_courses and course_ids:
                found = session.execute(text('SELECT id FROM course WHERE tenant_id=:tenant AND id=ANY(CAST(:ids AS uuid[])) FOR SHARE'), {'tenant': user.tenant_id, 'ids': course_ids}).all()
                if len(found) != len(course_ids):
                    raise HTTPException(404, 'One or more courses were not found')
            if program_id is None:
                names = ','.join(columns)
                binds = ','.join(':' + key for key in columns)
                program_id = session.execute(text(f'INSERT INTO program (tenant_id,{names}) VALUES (:tenant,{binds}) RETURNING id'), params).scalar_one()
                params['id'] = program_id
            elif columns:
                sets = ','.join(f'{column}=:{column}' for column in columns)
                session.execute(text(f'UPDATE program SET {sets} WHERE tenant_id=:tenant AND id=:id'), params)
            if replace_courses:
                params['ids'] = course_ids
                session.execute(text('DELETE FROM program_course WHERE tenant_id=:tenant AND program_id=:id AND NOT (course_id=ANY(CAST(:ids AS uuid[])))'), params)
                # Preserve the original ranks of retained courses; append newly added courses.
                current = set(session.scalars(text('SELECT course_id FROM program_course WHERE tenant_id=:tenant AND program_id=:id'), params))
                rank = session.scalar(text('SELECT COALESCE(MAX(rank),-1)+1 FROM program_course WHERE tenant_id=:tenant AND program_id=:id'), params)
                for course in course_ids:
                    if course not in current:
                        session.execute(text('INSERT INTO program_course (tenant_id,program_id,course_id,rank) VALUES (:tenant,:id,:course,:rank)'), {**params, 'course': course, 'rank': rank})
                        rank += 1
            if 'name' in columns:
                # Keep the denormalized lead label in the same atomic transaction.
                session.execute(text('UPDATE lead SET program=:name WHERE tenant_id=:tenant AND program_id=:id'), params)
            return {'program': detail(session, user, program_id)}
    except IntegrityError:
        raise HTTPException(409, 'Program conflicts with an existing record') from None


@router.post('', status_code=201)
def create_program(body: ProgramCreate, user: LeadAdmin):
    return save(body, user)


@router.patch('/{program_id}')
def update_program(program_id: UUID, body: ProgramPatch, user: LeadAdmin):
    return save(body, user, program_id)
