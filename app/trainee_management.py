"""Admin-only trainee profiles, enrollment dates, batch placement and renewals."""
import json
from datetime import date, datetime, time, timezone
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .database import lms_connection
from .identity_admin import management_get, management_list, management_patch
from .trainee_access import TraineeProfile, six_months

admin = require_permission('admin:dashboards')
router = APIRouter(prefix='/api/lms/admin/trainee-management', tags=['Trainee management'],
                   dependencies=[Depends(admin)])


def trainee_identity(user_id):
    path = 'users/' + quote(user_id, safe='')
    identity = management_get(path, {})
    roles = {r.get('name') for r in management_list(path + '/roles')}
    if not roles.intersection({'trainee', 'learner'}) or roles.intersection({'admin', 'trainer', 'reporter'}):
        raise HTTPException(400, 'Select a trainee account, not a staff account')
    return identity


def mirror(db, identity):
    db.execute('''INSERT INTO "User" (id,name,email) VALUES (%s,%s,%s)
        ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name,email=EXCLUDED.email''',
        (identity['user_id'], identity.get('name') or identity.get('email') or 'Trainee', identity.get('email') or ''))
    db.execute('''UPDATE "User" SET "traineeId"='FSI'||nextval('trainee_id_sequence')::text
        WHERE id=%s AND "traineeId" IS NULL''', (identity['user_id'],))


def audit(db, principal, user_id, action, detail):
    db.execute('''INSERT INTO "TraineeAccessAudit" ("userId","actorId",action,detail)
        VALUES (%s,%s,%s,%s::jsonb)''', (user_id, principal.subject, action, json.dumps(detail, default=str)))


@router.get('')
def overview(email: Annotated[str, Query(min_length=3, max_length=254)]):
    users = management_get('users-by-email', {'email': email.strip().lower()})
    if len(users) != 1:
        raise HTTPException(404 if not users else 409, 'A unique trainee account could not be found')
    identity = trainee_identity(users[0]['user_id'])
    uid = identity['user_id']
    with lms_connection() as db:
        state = db.execute('SELECT * FROM "TraineeAccessState" WHERE "userId"=%s', (uid,)).fetchone() or {}
        local = db.execute('SELECT "traineeId" FROM "User" WHERE id=%s', (uid,)).fetchone() or {}
        enrollments = db.execute('''SELECT e.*,p.title,b.name AS "batchName",
            CASE WHEN e.status='CANCELLED' THEN 'Cancelled'
              WHEN e.status='EXPIRED' OR e."expiresAt"<=now() THEN 'Expired'
              WHEN e.status='COMPLETED' THEN 'Completed' ELSE 'Active' END AS "accessStatus"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
            LEFT JOIN "TrainingBatch" b ON b.id=e."trainingBatchId"
            WHERE e."userId"=%s ORDER BY e."enrolledAt" DESC''', (uid,)).fetchall()
        courses = db.execute('SELECT id,title FROM "TrainingProgram" WHERE NOT archived ORDER BY title').fetchall()
        batches = db.execute('''SELECT id,name,"trainingProgramId",status,capacity FROM "TrainingBatch"
            WHERE status IN ('UPCOMING','RUNNING') ORDER BY name''').fetchall()
        history = db.execute('''SELECT action,detail,"createdAt" FROM "TraineeAccessAudit"
            WHERE "userId"=%s ORDER BY "createdAt" DESC,id DESC LIMIT 20''', (uid,)).fetchall()
        certificates = db.execute('''SELECT c.id,c.serial,c."issuedAt",c."revokedAt",p.title
            FROM "TrainingCertificate" c JOIN "TrainingProgram" p ON p.id=c."trainingProgramId"
            WHERE c."userId"=%s ORDER BY c."issuedAt" DESC,c.id DESC''', (uid,)).fetchall()
    return dict(user=dict(id=uid, name=identity.get('name'), email=identity.get('email'),
        traineeId=local.get('traineeId'), blocked=bool(identity.get('blocked'))), profile=state.get('profile'),
        manualHold=state.get('manualHold', False), holdReason=state.get('holdReason', ''),
        enrollments=enrollments, courses=courses, batches=batches, history=history, certificates=certificates)


class UserBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    userId: str = Field(min_length=1, max_length=255)


class ProfileBody(UserBody):
    profile: TraineeProfile


@router.put('/profile')
def save_profile(body: ProfileBody, principal: Annotated[Principal, Depends(admin)]):
    identity = trainee_identity(body.userId)
    name = f'{body.profile.firstName} {body.profile.lastName}'
    management_patch('users/' + quote(body.userId, safe=''), {'name': name})
    with lms_connection() as db:
        mirror(db, {**identity, 'name': name})
        db.execute('''INSERT INTO "TraineeAccessState" ("userId",profile) VALUES (%s,%s::jsonb)
            ON CONFLICT ("userId") DO UPDATE SET profile=EXCLUDED.profile,"updatedAt"=now()''',
            (body.userId, body.profile.model_dump_json()))
        audit(db, principal, body.userId, 'Profile updated', {'fields': list(TraineeProfile.model_fields)})
    return {'message': 'Trainee profile saved'}


class HoldBody(UserBody):
    manualHold: bool = Field(strict=True)
    reason: str = Field(min_length=3, max_length=500)


@router.put('/hold')
def set_hold(body: HoldBody, principal: Annotated[Principal, Depends(admin)]):
    trainee_identity(body.userId)
    with lms_connection() as db:
        db.execute('''INSERT INTO "TraineeAccessState" ("userId","manualHold","holdReason") VALUES (%s,%s,%s)
            ON CONFLICT ("userId") DO UPDATE SET "manualHold"=EXCLUDED."manualHold",
            "holdReason"=EXCLUDED."holdReason","updatedAt"=now()''', (body.userId, body.manualHold, body.reason))
        audit(db, principal, body.userId, 'Access hold applied' if body.manualHold else 'Access hold removed', {'reason': body.reason})
    return {'message': 'Access hold updated; enrollment dates and identity blocks are unchanged'}


def lock_course(db, program_id):
    course = db.execute('SELECT id,archived FROM "TrainingProgram" WHERE id=%s FOR UPDATE', (program_id,)).fetchone()
    if not course or course['archived']:
        raise HTTPException(400, 'Choose an available course')


def check_batch(db, batch_id, program_id, user_id):
    if batch_id is None:
        return
    batch = db.execute('SELECT * FROM "TrainingBatch" WHERE id=%s FOR UPDATE', (batch_id,)).fetchone()
    if not batch or batch['trainingProgramId'] != program_id or batch['status'] not in ('UPCOMING', 'RUNNING'):
        raise HTTPException(400, 'Choose an upcoming or ongoing batch belonging to this course')
    seats = db.execute('''SELECT count(*) AS n FROM "Enrollment" WHERE "trainingBatchId"=%s
        AND "userId"<>%s AND status IN ('ACTIVE','COMPLETED') AND ("expiresAt" IS NULL OR "expiresAt">now())''',
        (batch_id, user_id)).fetchone()['n']
    if batch['capacity'] is not None and seats >= batch['capacity']:
        raise HTTPException(409, 'This batch is full')


class EnrollBody(UserBody):
    trainingProgramId: int = Field(gt=0)
    trainingBatchId: int | None = Field(default=None, gt=0)
    enrolledOn: date


@router.post('/enrollments', status_code=201)
def enroll(body: EnrollBody, principal: Annotated[Principal, Depends(admin)]):
    today = datetime.now(timezone.utc).date()
    start = datetime.combine(body.enrolledOn, time.min)
    expiry = six_months(start)
    if body.enrolledOn > today or expiry.date() <= today:
        raise HTTPException(400, 'Enrollment must start today or earlier and its six-month expiry must be in the future')
    identity = trainee_identity(body.userId)
    with lms_connection() as db:
        lock_course(db, body.trainingProgramId)
        existing = db.execute('SELECT id FROM "Enrollment" WHERE "userId"=%s AND "trainingProgramId"=%s',
            (body.userId, body.trainingProgramId)).fetchone()
        if existing:
            raise HTTPException(409, 'This course already has an enrollment; use renew or change batch')
        check_batch(db, body.trainingBatchId, body.trainingProgramId, body.userId)
        mirror(db, identity)
        row = db.execute('''INSERT INTO "Enrollment" ("userId","trainingProgramId","trainingBatchId",
            status,"enrolledAt","expiresAt","enrolledBy","progressPct","updatedAt")
            VALUES (%s,%s,%s,'ACTIVE',%s,%s,%s,0,now()) RETURNING id''',
            (body.userId, body.trainingProgramId, body.trainingBatchId, start, expiry, principal.subject)).fetchone()
        db.execute('''UPDATE "TrainingProgram" SET users=array_append(users,%s),"updatedAt"=now()
            WHERE id=%s AND NOT (%s=ANY(users))''', (body.userId, body.trainingProgramId, body.userId))
        audit(db, principal, body.userId, 'Course enrolled', dict(enrollmentId=row['id'], courseId=body.trainingProgramId,
            batchId=body.trainingBatchId, enrolledAt=start, expiresAt=expiry))
    return {'message': 'Course assigned with six months of access', 'enrollmentId': row['id']}


class RenewBody(UserBody):
    expiresOn: date
    reason: str = Field(min_length=3, max_length=500)


class BatchBody(UserBody):
    trainingBatchId: int | None = Field(default=None, gt=0)
    reason: str = Field(min_length=3, max_length=500)


def existing_enrollment(db, enrollment_id, user_id):
    row = db.execute('SELECT * FROM "Enrollment" WHERE id=%s AND "userId"=%s', (enrollment_id, user_id)).fetchone()
    if not row:
        raise HTTPException(404, 'Enrollment not found')
    lock_course(db, row['trainingProgramId'])
    # All enrollment writers acquire the parent course lock first.
    return db.execute('SELECT * FROM "Enrollment" WHERE id=%s AND "userId"=%s FOR UPDATE',
        (enrollment_id, user_id)).fetchone()


@router.post('/enrollments/{enrollment_id}/renew')
def renew(enrollment_id: int, body: RenewBody, principal: Annotated[Principal, Depends(admin)]):
    trainee_identity(body.userId)
    expiry = datetime.combine(body.expiresOn, time.min, tzinfo=timezone.utc)
    if expiry <= datetime.now(timezone.utc):
        raise HTTPException(400, 'New expiry must be in the future')
    with lms_connection() as db:
        row = existing_enrollment(db, enrollment_id, body.userId)
        if row['expiresAt'] and expiry <= row['expiresAt']:
            raise HTTPException(400, 'Renewal must extend the existing expiry')
        if row['expiresAt'] is None and row['status'] in ('ACTIVE', 'COMPLETED'):
            raise HTTPException(400, 'This existing enrollment has unlimited access; it does not need renewal')
        check_batch(db, row['trainingBatchId'], row['trainingProgramId'], body.userId)
        db.execute('''UPDATE "Enrollment" SET "expiresAt"=%s,status=%s,"updatedAt"=now() WHERE id=%s''',
            (expiry.replace(tzinfo=None), 'COMPLETED' if row['completedAt'] else 'ACTIVE', enrollment_id))
        db.execute('''UPDATE "TrainingProgram" SET users=array_append(users,%s),"updatedAt"=now()
            WHERE id=%s AND NOT (%s=ANY(users))''', (body.userId, row['trainingProgramId'], body.userId))
        audit(db, principal, body.userId, 'Access renewed', dict(enrollmentId=enrollment_id,
            previousExpiry=row['expiresAt'], expiresAt=expiry, reason=body.reason))
    return {'message': 'Access renewed. Manual holds and identity blocks must be removed separately.'}


@router.patch('/enrollments/{enrollment_id}/batch')
def assign_batch(enrollment_id: int, body: BatchBody, principal: Annotated[Principal, Depends(admin)]):
    trainee_identity(body.userId)
    with lms_connection() as db:
        row = existing_enrollment(db, enrollment_id, body.userId)
        check_batch(db, body.trainingBatchId, row['trainingProgramId'], body.userId)
        db.execute('UPDATE "Enrollment" SET "trainingBatchId"=%s,"updatedAt"=now() WHERE id=%s',
            (body.trainingBatchId, enrollment_id))
        audit(db, principal, body.userId, 'Batch changed', dict(enrollmentId=enrollment_id,
            previousBatchId=row['trainingBatchId'], batchId=body.trainingBatchId, reason=body.reason))
    return {'message': 'Batch assignment updated'}
