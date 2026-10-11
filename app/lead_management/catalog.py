import json
from pathlib import Path
from uuid import UUID
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from .database import tenant_session
from .identity import LeadAdmin

router = APIRouter(prefix='/api/lead-management', tags=['Lead Management catalog'])
OPTIONS = json.loads(Path(__file__).with_name('catalog_options.json').read_text(encoding='utf-8'))
COUNTS = {
    'stack': '(SELECT COUNT(*)::int FROM program p WHERE p.tenant_id=x.tenant_id AND p.stack_id=x.id) AS "programCount"',
    'course': '''(SELECT COUNT(*)::int FROM program_course p WHERE p.tenant_id=x.tenant_id AND p.course_id=x.id) AS "programCount",
        (SELECT COUNT(*)::int FROM cohort c WHERE c.tenant_id=x.tenant_id AND c.course_id=x.id) AS "batchCount",
        (SELECT COUNT(*)::int FROM cohort c WHERE c.tenant_id=x.tenant_id AND c.course_id=x.id AND c.status='running') AS "runningBatchCount",
        (SELECT COUNT(*)::int FROM batch_assignment b JOIN cohort c ON c.id=b.cohort_id AND c.tenant_id=b.tenant_id WHERE c.tenant_id=x.tenant_id AND c.course_id=x.id AND b.status='active') AS "activeLearners"''',
}


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    enabled: bool = Field(default=True, strict=True)


class ItemPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    enabled: bool | None = Field(default=None, strict=True)

    @field_validator('name', 'enabled')
    @classmethod
    def not_null(cls, value):
        if value is None:
            raise ValueError('This field cannot be null')
        return value


def rows(session, sql, tenant, **params):
    return [dict(row) for row in session.execute(text(sql), dict(tenant=tenant, **params)).mappings()]


def read_items(table, user, session=None, item_id=None):
    sql = f'SELECT x.id,x.name,x.description,x.enabled,{COUNTS[table]} FROM {table} x WHERE x.tenant_id=:tenant'
    if item_id is not None:
        sql += ' AND x.id=:id'
    sql += ' ORDER BY x.enabled DESC,x.name'
    if session is not None:
        return rows(session, sql, user.tenant_id, id=item_id)
    with tenant_session(user.tenant_id) as session:
        return rows(session, sql, user.tenant_id, id=item_id)


def check_name(session, table, tenant, name, item_id=None):
    # Table names originate exclusively from the fixed callers below.
    session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 7102))'), {'key': tenant + ':' + table + ':' + name.lower()})
    result = session.execute(text(f'SELECT id FROM {table} WHERE tenant_id=:tenant AND LOWER(name)=LOWER(:name) AND (CAST(:id AS uuid) IS NULL OR id<>:id)'),
        dict(tenant=tenant, name=name, id=item_id)).first()
    if result:
        raise HTTPException(409, 'An item with that name already exists')


def write_item(table, body, user, item_id=None):
    fields = body.model_dump(exclude_unset=item_id is not None)
    try:
        with tenant_session(user.tenant_id) as session:
            if fields.get('name'):
                check_name(session, table, user.tenant_id, fields['name'], item_id)
            params = {**fields, 'tenant': user.tenant_id, 'id': item_id}
            if item_id is None:
                item_id = session.execute(text(f'INSERT INTO {table} (tenant_id,name,description,enabled) VALUES (:tenant,:name,:description,:enabled) RETURNING id'), params).scalar_one()
            elif fields:
                sets = ','.join(f'"{column}"=:{column}' for column in fields)
                changed = session.execute(text(f'UPDATE {table} SET {sets} WHERE tenant_id=:tenant AND id=:id RETURNING id'), params).first()
                if not changed:
                    raise HTTPException(404, 'Item not found')
            elif table == 'course':
                raise HTTPException(400, 'No fields to update')
            result = read_items(table, user, session, item_id)
            if not result:
                raise HTTPException(404, 'Item not found')
            return {table: result[0]}
    except IntegrityError:
        raise HTTPException(409, 'Conflicting catalog item') from None


@router.get('/stacks')
def stacks(user: LeadAdmin):
    return {'stacks': read_items('stack', user)}


@router.post('/stacks', status_code=201)
def create_stack(body: ItemCreate, user: LeadAdmin):
    return write_item('stack', body, user)


@router.patch('/stacks/{item_id}')
def update_stack(item_id: UUID, body: ItemPatch, user: LeadAdmin):
    return write_item('stack', body, user, item_id)


@router.get('/courses')
def courses(user: LeadAdmin):
    return {'courses': read_items('course', user)}


@router.post('/courses', status_code=201)
def create_course(body: ItemCreate, user: LeadAdmin):
    return write_item('course', body, user)


@router.patch('/courses/{item_id}')
def update_course(item_id: UUID, body: ItemPatch, user: LeadAdmin):
    return write_item('course', body, user, item_id)


@router.get('/catalog')
def catalog(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        programs = rows(session, '''SELECT p.id,p.name,p.price::text AS price,p.stack_id AS "stackId",s.name AS "stackName"
            FROM program p LEFT JOIN stack s ON s.id=p.stack_id AND s.tenant_id=p.tenant_id WHERE p.tenant_id=:tenant AND p.enabled ORDER BY s.name NULLS LAST,p.name''', user.tenant_id)
        courses = rows(session, 'SELECT id,name,description FROM course WHERE tenant_id=:tenant AND enabled ORDER BY name', user.tenant_id)
        staff = rows(session, 'SELECT id,name,email,role FROM app_user WHERE tenant_id=:tenant AND active ORDER BY name', user.tenant_id)
        advisors = [item for item in staff if item['role'] in ('admin', 'advisor')]
        employees = sorted([item for item in staff if item['role'] in ('admin','advisor','service_rep')], key=lambda item: {'admin': 0, 'service_rep': 1, 'advisor': 2}[item['role']])
    return dict(programs=programs, courses=courses, advisors=advisors, employees=employees, staff=staff, **OPTIONS)
