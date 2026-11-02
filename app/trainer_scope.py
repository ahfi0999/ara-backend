"""Who may change a course or batch: admins everywhere, trainers only where assigned.

Trainers (permission ``read:assigned-training`` and an active TrainerProfile) may edit
the content of courses they are assigned to, directly or through one of the course's
batches, and work with batches they are assigned to. Changes go live immediately and
every trainer change is written to the append-only activity log. Removing content
that trainees may already have progress on (modules, existing lessons) stays admin-only.
"""
import json
from typing import Annotated
from fastapi import Depends, HTTPException
from sqlalchemy import text
from .auth import Principal, authenticate

ADMIN_EDIT = 'update:training-programs'
TRAINER = 'read:assigned-training'

_COURSE = '''SELECT 1 FROM "TrainerProfile" t WHERE t."userId"=%s AND t.active AND (
    EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a
      WHERE a."trainerId"=t."userId" AND a."trainingProgramId"=%s)
    OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a JOIN "TrainingBatch" b ON b.id=a."trainingBatchId"
      WHERE a."trainerId"=t."userId" AND b."trainingProgramId"=%s))'''
_BATCH = '''SELECT 1 FROM "TrainerProfile" t JOIN "TrainerBatchAssignment" a ON a."trainerId"=t."userId"
    WHERE t."userId"=%s AND t.active AND a."trainingBatchId"=%s'''
_ANY = '''SELECT 1 FROM "TrainerProfile" t WHERE t."userId"=%s AND t.active AND (
    EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a WHERE a."trainerId"=t."userId")
    OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a WHERE a."trainerId"=t."userId"))'''


def is_admin(principal: Principal) -> bool:
    return 'admin:dashboards' in principal.permissions or ADMIN_EDIT in principal.permissions


def editor(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
    """Dependency: refuse anyone who can never edit content, before any database work."""
    if not is_admin(principal) and TRAINER not in principal.permissions:
        raise HTTPException(403, 'Insufficient permissions')
    return principal


Editor = Annotated[Principal, Depends(editor)]


def _orm(sql: str) -> str:
    # The same queries for SQLAlchemy sessions: positional %s become :p0, :p1 ...
    parts = sql.split('%s')
    return ''.join(part + (f':p{i}' if i < len(parts) - 1 else '') for i, part in enumerate(parts))


def _exists(db, sql: str, params: tuple, orm: bool) -> bool:
    if orm:
        return db.execute(text(_orm(sql)), {f'p{i}': v for i, v in enumerate(params)}).first() is not None
    return db.execute(sql, params).fetchone() is not None


def course_editor(db, principal: Principal, program_id: int, *, orm: bool = False) -> str:
    """Return 'admin' or 'trainer', or raise 403 when the caller may not edit this course."""
    if is_admin(principal):
        return 'admin'
    if TRAINER in principal.permissions and _exists(db, _COURSE, (principal.subject, program_id, program_id), orm):
        return 'trainer'
    raise HTTPException(403, 'You can only change courses assigned to you')


def batch_trainer(db, principal: Principal, batch_id: int) -> str:
    """Return 'admin' or 'trainer', or raise 403 when the caller does not run this batch."""
    if 'admin:dashboards' in principal.permissions:
        return 'admin'
    if TRAINER in principal.permissions and _exists(db, _BATCH, (principal.subject, batch_id), False):
        return 'trainer'
    raise HTTPException(403, 'You can only work with batches assigned to you')


def any_assignment(db, principal: Principal) -> bool:
    return TRAINER in principal.permissions and _exists(db, _ANY, (principal.subject,), False)


def log_change(db, principal: Principal, role: str, action: str, detail: dict, *, orm: bool = False):
    """Trainer changes go to the append-only activity log under the trainer's own account."""
    if role != 'trainer':
        return
    values = (principal.subject, principal.subject, action, json.dumps(detail, default=str))
    sql = '''INSERT INTO "TraineeAccessAudit" ("userId","actorId",action,detail) VALUES (%s,%s,%s,%s::jsonb)'''
    if orm:
        db.execute(text('''INSERT INTO "TraineeAccessAudit" ("userId","actorId",action,detail)
            VALUES (:p0,:p1,:p2,CAST(:p3 AS jsonb))'''), {f'p{i}': v for i, v in enumerate(values)})
    else:
        db.execute(sql, values)
