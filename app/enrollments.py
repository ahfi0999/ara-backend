import json
import re
from typing import Annotated
from urllib.parse import quote
from datetime import datetime
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update, func
from sqlalchemy.dialects.postgresql import insert
from .auth import Principal, require_permission
from .identity_admin import management_get
from .models import AppEvent, Enrollment, TrainingProgram, User, record
from .trainee_access import six_months
from .trainee_management import trainee_identity
from .orm import unit_of_work
from .admin_activity import record_activity

router = APIRouter(prefix='/api/lms/training-programs', tags=['Enrollments'])


@router.get('/batch-management', dependencies=[Depends(require_permission('admin:dashboards'))])
def batch_management():
    with unit_of_work() as db:
        programs = db.scalars(select(TrainingProgram).where(TrainingProgram.archived.is_(False)).order_by(TrainingProgram.title)).all()
        return [dict(id=p.id, title=p.title, enrolledCount=len(p.users or [])) for p in programs]


@router.get('/{program_id}/export-enrolled-users', dependencies=[Depends(require_permission('read:users')), Depends(require_permission('read:training-programs'))])
def export_enrolled(program_id: int):
    import csv
    import io
    from fastapi.responses import Response
    with unit_of_work() as db:
        program = db.get(TrainingProgram, program_id)
        if program is None:
            raise HTTPException(404, 'Training program not found')
        ids = program.users or []
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(['user_id', 'name', 'email', 'last_login'])
    for start in range(0, len(ids), 10):
        subset = ids[start:start+10]
        users = management_get('users', {'q': 'user_id:(' + ' OR '.join(json.dumps(x) for x in subset) + ')',
            'per_page': 100, 'search_engine': 'v3', 'fields': 'user_id,name,email,last_login'})
        for user in users:
            values = [str(user.get(k) or ('never' if k == 'last_login' else '')) for k in ('user_id','name','email','last_login')]
            writer.writerow(["'" + x if x.startswith(('=', '+', '-', '@', '\t', '\r')) else x for x in values])
    return Response(output.getvalue(), media_type='text/csv', headers={
        'Content-Disposition': f'attachment; filename="training-program-{program_id}-enrolled.csv"'})


def audit(db, actor: Principal, action: str, users: list[str], program_id: int):
    # Use the verified subject, never an actor supplied by the browser.
    if not db.get(User, actor.subject):
        profile = management_get('users/' + quote(actor.subject, safe=''), {})
        db.execute(insert(User).values(id=actor.subject, name=profile.get('name') or actor.subject,
            email=profile.get('email') or '').on_conflict_do_nothing(index_elements=[User.id]))
    db.add(AppEvent(userId=actor.subject, data={'action': action, 'trainees': users, 'trainingProgramId': program_id}))


class UnenrollBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    trainingProgramId: int = Field(gt=0)
    userId: str = Field(min_length=1, max_length=255)


class BulkUnenrollBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userIds: list[str] = Field(min_length=1, max_length=500)


def cancel(program_id: int, ids: list[str], principal: Principal, action: str):
    if any(not x or len(x) > 255 for x in ids):
        raise HTTPException(422, 'Invalid user IDs')
    with unit_of_work() as db:
        program = db.scalar(select(TrainingProgram).where(TrainingProgram.id == program_id).with_for_update())
        if program is None:
            raise HTTPException(404, 'Training program not found')
        program.users = [x for x in program.users or [] if x not in set(ids)]
        db.execute(update(Enrollment).where(Enrollment.trainingProgramId == program_id, Enrollment.userId.in_(ids))
            .values(status='CANCELLED', updatedAt=func.now()))
        audit(db, principal, action, ids, program_id)
        for user_id in ids:
            record_activity(db, principal, user_id, 'Course access cancelled', {'trainingProgramId': program_id}, orm=True)


@router.post('/unenroll', dependencies=[Depends(require_permission('update:users'))])
def unenroll(body: UnenrollBody, principal: Annotated[Principal, Depends(require_permission('update:training-programs'))]):
    cancel(body.trainingProgramId, [body.userId], principal, 'unenroll')
    return {'result': 'success', 'message': 'User unenrolled'}


@router.post('/{program_id}/bulk-unenroll', dependencies=[Depends(require_permission('update:users'))])
def bulk_unenroll(program_id: int, body: BulkUnenrollBody,
                  principal: Annotated[Principal, Depends(require_permission('update:training-programs'))]):
    ids = list(dict.fromkeys(body.userIds))
    cancel(program_id, ids, principal, 'bulk-unenroll')
    return {'result': 'success', 'message': f'{len(ids)} user{"s" if len(ids) != 1 else ""} unenrolled'}


@router.post('/{program_id}/bulk-enroll')
def bulk_enroll(program_id: int, body: Annotated[str | list[str], Body()],
                principal: Annotated[Principal, Depends(require_permission('update:training-programs'))]):
    emails = [x.strip().lower() for x in (body.split(',') if isinstance(body, str) else body)]
    if not 1 <= len(emails) <= 200 or any(not re.fullmatch(r'[^\s@,]+@[^\s@,]+\.[^\s@,]+', x) or len(x) > 254 for x in emails):
        raise HTTPException(422, 'Provide between 1 and 200 valid email addresses')
    with unit_of_work() as db:
        if db.get(TrainingProgram, program_id) is None:
            raise HTTPException(404, 'Training program not found')
    results = []
    for email in emails:
        matches = management_get('users-by-email', {'email': email})
        if len(matches) != 1 or not matches[0].get('user_id'):
            results.append({'email': email, 'result': 'error', 'message': 'Select a unique trainee account'})
            continue
        try:
            user = trainee_identity(matches[0]['user_id'])
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            results.append({'email': email, 'result': 'error', 'message': exc.detail})
            continue
        user_id = user['user_id']
        # Lock the parent so concurrent enrolments can't lose legacy membership.
        with unit_of_work() as db:
            program = db.scalar(select(TrainingProgram).where(TrainingProgram.id == program_id).with_for_update())
            if program is None:
                raise HTTPException(404, 'Training program not found')
            if program.archived:
                results.append({'email': email, 'result': 'error', 'message': 'Cannot enroll in an archived course'})
                continue
            enrollment = db.scalar(select(Enrollment).where(Enrollment.userId == user_id, Enrollment.trainingProgramId == program_id))
            already = enrollment is not None and enrollment.status in ('ACTIVE', 'COMPLETED') and (
                enrollment.expiresAt is None or enrollment.expiresAt > datetime.utcnow())
            if already:
                results.append({'email': email, 'result': 'error', 'message': 'User already enrolled'})
                continue
            if enrollment is not None:
                results.append({'email': email, 'result': 'error',
                    'message': 'Access has ended. Review renewal in the trainee profile.'})
                continue
            program.users = list(dict.fromkeys([*(program.users or []), user_id]))
            db.add(Enrollment(userId=user_id, trainingProgramId=program_id, enrolledBy=principal.subject,
                expiresAt=six_months(datetime.utcnow())))
            db.execute(insert(User).values(id=user_id, name=user.get('name') or email, email=email)
                .on_conflict_do_nothing(index_elements=[User.id]))
            audit(db, principal, 'enroll', [email], program_id)
            record_activity(db, principal, user_id, 'Course access assigned',
                {'trainingProgramId': program_id}, orm=True)
        results.append({'email': email, 'result': 'success'})
    return results


@router.get('/{program_id}/enrolled-by', dependencies=[Depends(require_permission('read:users')), Depends(require_permission('read:training-programs'))])
def enrolled_by(program_id: int, page: Annotated[int, Query(ge=0)] = 0):
    with unit_of_work() as db:
        program = db.get(TrainingProgram, program_id)
        if program is None:
            raise HTTPException(404, 'Training program not found')
        ids = program.users or []
    subset = ids[page * 10:page * 10 + 10]
    users = management_get('users', {'q': 'user_id:(' + ' OR '.join(json.dumps(x) for x in subset) + ')',
        'search_engine': 'v3', 'per_page': 10, 'fields': 'user_id,name,picture,last_login,email,email_verified'}) if subset else []
    return {'result': 'success', 'page': page, 'total': len(ids), 'users': [dict(id=u['user_id'],
        name=u.get('name'), email=u.get('email'), picture=u.get('picture'), lastLogin=u.get('last_login'),
        emailVerified=u.get('email_verified')) for u in users]}


@router.get('/{program_id}/app-events', dependencies=[Depends(require_permission('read:app_events'))])
def events(program_id: int, type: str):
    if type != 'TRAINING_PROGRAM_ACCESS':
        raise HTTPException(400, 'Invalid data provided')
    with unit_of_work() as db:
        rows = db.execute(select(AppEvent, User).join(User, User.id == AppEvent.userId)
            .where(AppEvent.type == type, AppEvent.data['trainingProgramId'].as_integer() == program_id)
            .order_by(AppEvent.createdAt.desc())).all()
        return [{**record(event), 'user': record(user)} for event, user in rows]
