"""Trainer workspace: the trainer's batches, attendance marking and batch announcements.

Trainers only see and change batches assigned to them (TrainerBatchAssignment).
Learners read announcements for the batches they are actively enrolled in.
Announcements need the "BatchAnnouncement" table (migrations/20261101_batch_announcements.sql);
until it exists, reads report ``available: false`` and writes answer 409.
"""
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .batch_workflow import AttendanceInput, save_attendance
from .database import lms_connection
from .trainer_scope import batch_trainer, log_change

router = APIRouter(prefix='/api/lms', tags=['Trainer workspace'])
Trainer = Annotated[Principal, Depends(require_permission('read:assigned-training'))]
Learner = Annotated[Principal, Depends(require_permission('read:my-training'))]


def _table(db, name: str) -> bool:
    return bool(db.execute('SELECT to_regclass(%s) AS name', (f'"{name}"',)).fetchone()['name'])


@router.get('/trainer/batches')
def my_batches(principal: Trainer):
    """Batches this trainer runs, with trainees, past and upcoming sessions and saved attendance."""
    with lms_connection() as db:
        batches = db.execute('''SELECT b.id,b.name,b.status::text AS status,b."startDate",b."endDate",
              p.id AS "courseId",p.title AS "courseTitle"
            FROM "TrainerBatchAssignment" a
            JOIN "TrainerProfile" t ON t."userId"=a."trainerId" AND t.active
            JOIN "TrainingBatch" b ON b.id=a."trainingBatchId"
            JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" AND NOT p.archived
            WHERE a."trainerId"=%s AND b.status::text IN ('UPCOMING','RUNNING','COMPLETED')
            ORDER BY b."startDate" DESC''', (principal.subject,)).fetchall()
        ids = [b['id'] for b in batches]
        attendance = _table(db, 'BatchAttendance')
        announcements = _table(db, 'BatchAnnouncement')
        trainees = db.execute('''SELECT e."trainingBatchId" AS "batchId",u.id,u.name,u.email,e."progressPct"
            FROM "Enrollment" e JOIN "User" u ON u.id=e."userId"
            WHERE e."trainingBatchId"=ANY(%s) AND e.status IN ('ACTIVE','COMPLETED')
              AND (e."expiresAt" IS NULL OR e."expiresAt">now())
            ORDER BY u.name''', (ids,)).fetchall() if ids else []
        sessions = db.execute('''SELECT id,"trainingBatchId" AS "batchId",title,"scheduledStart","durationMinutes"
            FROM "ZoomSession" WHERE "trainingBatchId"=ANY(%s)
            ORDER BY "scheduledStart" DESC LIMIT 200''', (ids,)).fetchall() if ids else []
        marks = db.execute('''SELECT a."sessionId",u.email,a.status FROM "BatchAttendance" a
            JOIN "User" u ON u.id=a."userId" WHERE a."sessionId"=ANY(%s)''',
            ([s['id'] for s in sessions],)).fetchall() if attendance and sessions else []
    for batch in batches:
        batch['trainees'] = [{k: v for k, v in t.items() if k != 'batchId'} for t in trainees if t['batchId'] == batch['id']]
        batch['sessions'] = [
            {**{k: v for k, v in s.items() if k != 'batchId'},
             'marks': {m['email']: m['status'] for m in marks if m['sessionId'] == s['id']}}
            for s in sessions if s['batchId'] == batch['id']]
    return {'batches': batches, 'attendanceAvailable': attendance, 'announcementsAvailable': announcements}


@router.put('/trainer/batches/{batch_id}/attendance')
def trainer_attendance(batch_id: int, body: AttendanceInput, principal: Trainer):
    return save_attendance(batch_id, body, principal, check=lambda db: batch_trainer(db, principal, batch_id))


class AnnouncementInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=2000)


def _require_table(db):
    if not _table(db, 'BatchAnnouncement'):
        raise HTTPException(409, 'Announcements have not been enabled for this environment')


_LIST = '''SELECT n.id,n."trainingBatchId" AS "batchId",n.title,n.body,n."createdAt",
    n."authorId",COALESCE(NULLIF(u.name,''),'Trainer') AS "authorName"
    FROM "BatchAnnouncement" n LEFT JOIN "User" u ON u.id=n."authorId"'''


@router.get('/trainer/batches/{batch_id}/announcements')
def list_announcements(batch_id: int, principal: Trainer):
    with lms_connection() as db:
        batch_trainer(db, principal, batch_id)
        if not _table(db, 'BatchAnnouncement'):
            return {'available': False, 'items': []}
        items = db.execute(_LIST + ' WHERE n."trainingBatchId"=%s ORDER BY n."createdAt" DESC LIMIT 50',
            (batch_id,)).fetchall()
    return {'available': True, 'items': items}


@router.post('/trainer/batches/{batch_id}/announcements', status_code=201)
def post_announcement(batch_id: int, body: AnnouncementInput, principal: Trainer):
    with lms_connection() as db:
        role = batch_trainer(db, principal, batch_id)
        _require_table(db)
        row = db.execute('''INSERT INTO "BatchAnnouncement" ("trainingBatchId","authorId",title,body)
            VALUES (%s,%s,%s,%s) RETURNING id,"createdAt"''', (batch_id, principal.subject, body.title, body.body)).fetchone()
        log_change(db, principal, role, 'Announcement posted', dict(batchId=batch_id, announcementId=row['id'], title=body.title))
    return {'id': row['id'], 'createdAt': row['createdAt'], 'message': 'Announcement posted'}


@router.delete('/trainer/announcements/{announcement_id}')
def delete_announcement(announcement_id: int, principal: Trainer):
    with lms_connection() as db:
        _require_table(db)
        row = db.execute('SELECT "trainingBatchId","authorId",title FROM "BatchAnnouncement" WHERE id=%s FOR UPDATE',
            (announcement_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Announcement not found')
        role = batch_trainer(db, principal, row['trainingBatchId'])
        if role == 'trainer' and row['authorId'] != principal.subject:
            raise HTTPException(403, 'You can only remove your own announcements')
        db.execute('DELETE FROM "BatchAnnouncement" WHERE id=%s', (announcement_id,))
        log_change(db, principal, role, 'Announcement removed',
            dict(batchId=row['trainingBatchId'], announcementId=announcement_id, title=row['title']))
    return {'message': 'Announcement removed'}


@router.get('/trainee/announcements')
def my_announcements(principal: Learner):
    """Latest announcements for the batches this learner currently has access through."""
    with lms_connection() as db:
        if not _table(db, 'BatchAnnouncement'):
            return {'available': False, 'items': []}
        items = db.execute(_LIST + ''' JOIN "TrainingBatch" b ON b.id=n."trainingBatchId"
            WHERE EXISTS (SELECT 1 FROM "Enrollment" e WHERE e."userId"=%s AND e."trainingBatchId"=n."trainingBatchId"
                AND e.status IN ('ACTIVE','COMPLETED') AND (e."expiresAt" IS NULL OR e."expiresAt">now()))
            ORDER BY n."createdAt" DESC LIMIT 20''', (principal.subject,)).fetchall()
        names = {}
        if items:
            names = {r['id']: r['name'] for r in db.execute('SELECT id,name FROM "TrainingBatch" WHERE id=ANY(%s)',
                (list({i['batchId'] for i in items}),)).fetchall()}
    for item in items:
        item['batchName'] = names.get(item['batchId'])
        item.pop('authorId', None)
    return {'available': True, 'items': items}
