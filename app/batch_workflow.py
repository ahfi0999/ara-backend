"""Batch-centred administration using the existing LMS identities and enrollments."""
from datetime import date, datetime, time, timezone
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from .auth import Principal, require_permission
from .database import lms_connection
from .identity_admin import management_get
from .trainee_management import lock_course, check_batch, trainee_identity, mirror, audit
from .trainee_access import six_months
from .trainer_scope import log_change

Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')]
router = APIRouter(prefix='/api/lms/batch-workflow', tags=['Batches'])


class BatchInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=120)
    trainingProgramId: int = Field(gt=0)
    trainerIds: list[str] = Field(default_factory=list, max_length=20)
    startDate: date
    endDate: date
    capacity: int = Field(ge=1, le=10000)
    status: Literal['UPCOMING', 'RUNNING', 'COMPLETED', 'CANCELLED'] = 'UPCOMING'

    @model_validator(mode='after')
    def dates(self):
        if self.endDate < self.startDate:
            raise ValueError('End date must be on or after start date')
        return self


def batch_row(db, batch_id):
    row = db.execute('''SELECT b.*,p.title AS "courseTitle" FROM "TrainingBatch" b
        JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" WHERE b.id=%s''', (batch_id,)).fetchone()
    if not row:
        raise HTTPException(404, 'Batch not found')
    return row


@router.get('')
def index(principal: Admin):
    with lms_connection() as db:
        batches = db.execute('''SELECT b.*,p.title AS "courseTitle",
            (SELECT count(*) FROM "Enrollment" e WHERE e."trainingBatchId"=b.id
             AND e.status IN ('ACTIVE','COMPLETED') AND (e."expiresAt" IS NULL OR e."expiresAt">now())) AS enrolled
            FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
            ORDER BY b."createdAt" DESC,b.id DESC''').fetchall()
        courses = db.execute('SELECT id,title FROM "TrainingProgram" WHERE NOT archived ORDER BY title').fetchall()
        trainers = db.execute('''SELECT u.id,u.name FROM "TrainerProfile" t JOIN "User" u ON u.id=t."userId"
            WHERE t.active ORDER BY u.name''').fetchall()
    return dict(batches=batches, courses=courses, trainers=trainers)


@router.get('/{batch_id}')
def detail(batch_id: int, principal: Admin):
    with lms_connection() as db:
        batch = batch_row(db, batch_id)
        trainers = db.execute('''SELECT u.id,u.name FROM "TrainerBatchAssignment" a JOIN "User" u ON u.id=a."trainerId"
            WHERE a."trainingBatchId"=%s ORDER BY u.name''', (batch_id,)).fetchall()
        trainees = db.execute('''SELECT e.id,u.name,u.email,u."traineeId",e.status,e."progressPct",e."enrolledAt",e."expiresAt",
            CASE WHEN e.status='CANCELLED' THEN 'CANCELLED'
                 WHEN e.status='EXPIRED' OR e."expiresAt"<=now() THEN 'EXPIRED' ELSE e.status::text END AS "accessStatus"
            FROM "Enrollment" e JOIN "User" u ON u.id=e."userId"
            WHERE e."trainingBatchId"=%s ORDER BY u.name,u.id''', (batch_id,)).fetchall()
        sessions = db.execute('''SELECT s.id,s.title,s."scheduledStart",s."durationMinutes",u.name AS trainer
            FROM "ZoomSession" s LEFT JOIN "User" u ON u.id=s."trainerId"
            WHERE s."trainingBatchId"=%s ORDER BY s."scheduledStart" DESC''', (batch_id,)).fetchall()
        attendance_ready = bool(db.execute('SELECT to_regclass(\'"BatchAttendance"\') AS name').fetchone()['name'])
        attendance = db.execute('''SELECT a."sessionId",u.email,a.status FROM "BatchAttendance" a
            JOIN "ZoomSession" s ON s.id=a."sessionId" JOIN "User" u ON u.id=a."userId"
            WHERE s."trainingBatchId"=%s''', (batch_id,)).fetchall() if attendance_ready else []
    return dict(batch=batch, trainers=trainers, trainees=trainees, sessions=sessions,
                attendanceReady=attendance_ready, attendance=attendance)


def save_batch(body, batch_id=None):
    with lms_connection() as db:
        lock_course(db, body.trainingProgramId)
        if batch_id:
            current = db.execute('SELECT * FROM "TrainingBatch" WHERE id=%s FOR UPDATE', (batch_id,)).fetchone()
            if not current:
                raise HTTPException(404, 'Batch not found')
            if current['trainingProgramId'] != body.trainingProgramId:
                raise HTTPException(409, 'A batch cannot change course. Create a new batch instead.')
            occupied = db.execute('''SELECT count(*) AS n FROM "Enrollment" WHERE "trainingBatchId"=%s
                AND status IN ('ACTIVE','COMPLETED') AND ("expiresAt" IS NULL OR "expiresAt">now())''', (batch_id,)).fetchone()['n']
            if body.capacity < occupied:
                raise HTTPException(409, 'Capacity cannot be lower than the occupied seats')
        trainers = []
        for uid in sorted(set(body.trainerIds)):
            trainer = db.execute('''SELECT u.name FROM "TrainerProfile" t JOIN "User" u ON u.id=t."userId"
                WHERE t."userId"=%s AND t.active FOR SHARE OF t''', (uid,)).fetchone()
            if not trainer:
                raise HTTPException(400, 'Choose an active trainer')
            trainers.append(trainer['name'])
        values = (body.name, body.trainingProgramId, ', '.join(trainers) or None,
                  body.startDate, body.endDate, body.capacity, body.status)
        if batch_id:
            db.execute('''UPDATE "TrainingBatch" SET name=%s,"trainingProgramId"=%s,trainer=%s,
                "startDate"=%s,"endDate"=%s,capacity=%s,status=%s,"updatedAt"=now() WHERE id=%s''', (*values, batch_id))
        else:
            batch_id = db.execute('''INSERT INTO "TrainingBatch" (name,"trainingProgramId",trainer,"startDate","endDate",capacity,status)
                VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id''', values).fetchone()['id']
        db.execute('DELETE FROM "TrainerBatchAssignment" WHERE "trainingBatchId"=%s', (batch_id,))
        for uid in sorted(set(body.trainerIds)):
            db.execute('INSERT INTO "TrainerBatchAssignment" ("trainerId","trainingBatchId") VALUES (%s,%s)', (uid,batch_id))
    return {'id': batch_id}


@router.post('', status_code=201)
def create(body: BatchInput, principal: Admin):
    return save_batch(body)


@router.put('/{batch_id}')
def update(batch_id: int, body: BatchInput, principal: Admin):
    return save_batch(body, batch_id)


class AddTrainees(BaseModel):
    model_config = ConfigDict(extra='forbid')
    emails: list[Email] = Field(min_length=1, max_length=50)


def add_one(batch_id, email, principal):
    users = management_get('users-by-email', {'email': email})
    if len(users) != 1:
        raise HTTPException(409, 'Create a unique trainee account first')
    identity = trainee_identity(users[0]['user_id'])
    uid = identity['user_id']
    with lms_connection() as db:
        batch = batch_row(db, batch_id)
        program = batch['trainingProgramId']
        lock_course(db, program)
        existing = db.execute('SELECT * FROM "Enrollment" WHERE "userId"=%s AND "trainingProgramId"=%s FOR UPDATE', (uid,program)).fetchone()
        now = datetime.now(timezone.utc)
        if existing:
            if existing['status'] not in ('ACTIVE','COMPLETED') or (existing['expiresAt'] and existing['expiresAt'] <= now):
                raise HTTPException(409, 'Access has ended. Review renewal in the trainee profile.')
            if existing['trainingBatchId'] == batch_id:
                return 'Already in this batch'
            if existing['trainingBatchId'] is not None:
                raise HTTPException(409, 'Already assigned to another batch. Use Change batch in the trainee profile.')
        check_batch(db, batch_id, program, uid)
        if existing:
            db.execute('UPDATE "Enrollment" SET "trainingBatchId"=%s,"updatedAt"=now() WHERE id=%s', (batch_id,existing['id']))
            audit(db, principal, uid, 'Batch changed', dict(enrollmentId=existing['id'],previousBatchId=None,batchId=batch_id,reason='Added from batch roster'))
        else:
            mirror(db, identity)
            start = datetime.combine(now.date(), time.min)
            expiry = six_months(start)
            row = db.execute('''INSERT INTO "Enrollment" ("userId","trainingProgramId","trainingBatchId",status,"enrolledAt","expiresAt","enrolledBy","progressPct","updatedAt")
                VALUES (%s,%s,%s,'ACTIVE',%s,%s,%s,0,now()) RETURNING id''', (uid,program,batch_id,start,expiry,principal.subject)).fetchone()
            db.execute('''UPDATE "TrainingProgram" SET users=array_append(users,%s),"updatedAt"=now()
                WHERE id=%s AND NOT (%s=ANY(users))''', (uid,program,uid))
            audit(db, principal, uid, 'Course enrolled', dict(enrollmentId=row['id'],courseId=program,batchId=batch_id,enrolledAt=start,expiresAt=expiry))
    return 'Added to batch'


@router.post('/{batch_id}/trainees')
def add_trainees(batch_id: int, body: AddTrainees, principal: Admin):
    results = []
    for email in dict.fromkeys(str(e).lower().strip() for e in body.emails):
        try:
            message = add_one(batch_id, email, principal)
            results.append(dict(email=email, success=True, message=message))
        except HTTPException as exc:
            if exc.status_code >= 500:
                results.append(dict(email=email,success=False,message='Identity service unavailable. Retry this address.'))
            else:
                results.append(dict(email=email,success=False,message=exc.detail))
    return {'results': results}


class AttendanceMark(BaseModel):
    model_config = ConfigDict(extra='forbid')
    email: Email
    status: Literal['PRESENT','LATE','ABSENT','EXCUSED']


class AttendanceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sessionId: str = Field(min_length=1, max_length=200)
    marks: list[AttendanceMark] = Field(min_length=1, max_length=10000)


@router.put('/{batch_id}/attendance')
def mark_attendance(batch_id: int, body: AttendanceInput, principal: Admin):
    return save_attendance(batch_id, body, principal)


def save_attendance(batch_id: int, body: AttendanceInput, principal: Principal, check=None):
    """Shared by admins and assigned trainers; `check(db)` may refuse before anything is written."""
    with lms_connection() as db:
        role = check(db) if check else 'admin'
        if not db.execute('SELECT to_regclass(\'"BatchAttendance"\') AS name').fetchone()['name']:
            raise HTTPException(409, 'Attendance storage has not been enabled for this environment')
        batch = batch_row(db, batch_id)
        lock_course(db, batch['trainingProgramId'])
        session = db.execute('SELECT id,"scheduledStart" FROM "ZoomSession" WHERE id=%s AND "trainingBatchId"=%s FOR SHARE', (body.sessionId,batch_id)).fetchone()
        if not session:
            raise HTTPException(404, 'Session does not belong to this batch')
        start = session['scheduledStart']
        # ZoomSession stores UTC without a zone; compare like with like.
        now = datetime.now(timezone.utc) if start.tzinfo else datetime.now(timezone.utc).replace(tzinfo=None)
        if start > now:
            raise HTTPException(409, 'Attendance can be recorded after the session starts')
        for mark in body.marks:
            users = db.execute('''SELECT u.id FROM "Enrollment" e JOIN "User" u ON u.id=e."userId"
                WHERE e."trainingBatchId"=%s AND lower(u.email)=lower(%s)''', (batch_id,str(mark.email))).fetchall()
            if len(users) != 1:
                raise HTTPException(409, 'Choose a unique trainee in this batch')
            db.execute('''INSERT INTO "BatchAttendance" ("sessionId","userId",status,"markedBy") VALUES (%s,%s,%s,%s)
                ON CONFLICT ("sessionId","userId") DO UPDATE SET status=EXCLUDED.status,"markedBy"=EXCLUDED."markedBy","updatedAt"=now()''',
                (body.sessionId,users[0]['id'],mark.status,principal.subject))
        log_change(db, principal, role, 'Attendance marked',
            dict(batchId=batch_id, sessionId=body.sessionId, marks=len(body.marks)))
    return {'message': 'Attendance saved'}
