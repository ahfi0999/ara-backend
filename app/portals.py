"""Role portals. Identity always comes from the verified access token."""
from typing import Annotated
from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, authenticate, require_permission
from .database import lms_connection
from .trainee_access import access_restricted

router = APIRouter(prefix='/api/lms', tags=['Portals'])


@router.get('/me/profile')
def profile_summary(principal: Annotated[Principal, Depends(authenticate)]):
    is_trainee = 'read:my-training' in principal.permissions and not principal.permissions.intersection(
        {'admin:dashboards', 'read:assigned-training', 'read:reports'})
    with lms_connection() as db:
        count = db.execute('SELECT count(*) AS count FROM "Enrollment" WHERE "userId"=%s', (principal.subject,)).fetchone()['count']
        user = db.execute('SELECT "traineeId" FROM "User" WHERE id=%s', (principal.subject,)).fetchone() if is_trainee else None
    return {'enrolledCount': count, 'traineeId': user['traineeId'] if user else None}


def trainer_overview(subject: str):
    with lms_connection() as connection:
        profile = connection.execute('''
            SELECT u.name, t.bio, t.expertise FROM "TrainerProfile" t
            JOIN "User" u ON u.id=t."userId"
            WHERE t."userId"=%s AND t.active
        ''', (subject,)).fetchone()
        if not profile:
            return {'profile': None, 'programs': []}
        programs = connection.execute('''
            SELECT p.id, p.title FROM "TrainingProgram" p
            WHERE NOT p.archived AND (
              EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a
                WHERE a."trainerId"=%s AND a."trainingProgramId"=p.id)
              OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a
                JOIN "TrainingBatch" b ON b.id=a."trainingBatchId"
                WHERE a."trainerId"=%s AND b."trainingProgramId"=p.id))
            ORDER BY p.title
        ''', (subject, subject)).fetchall()
        enrollments = connection.execute('''
            SELECT e."trainingProgramId", e."userId",
              COALESCE(NULLIF(u.name,''),'Trainee') AS name,
              e."progressPct", e.status, b.name AS "batchName"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
            LEFT JOIN "User" u ON u.id=e."userId"
            LEFT JOIN "TrainingBatch" b ON b.id=e."trainingBatchId"
            WHERE NOT p.archived AND e.status != 'CANCELLED' AND (
              EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a
                WHERE a."trainerId"=%s AND a."trainingProgramId"=p.id)
              OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a
                WHERE a."trainerId"=%s AND a."trainingBatchId"=e."trainingBatchId"))
            ORDER BY e."enrolledAt" DESC
        ''', (subject, subject)).fetchall()
    for program in programs:
        program['trainees'] = [
            {key: value for key, value in row.items() if key != 'trainingProgramId'}
            for row in enrollments if row['trainingProgramId'] == program['id']
        ]
    return {'profile': profile, 'programs': programs}


@router.get('/trainer/overview', dependencies=[Depends(require_permission('read:assigned-progress'))])
def trainer(principal: Annotated[Principal, Depends(require_permission('read:assigned-training'))]):
    return trainer_overview(principal.subject)


def trainee_dashboard(subject: str):
    with lms_connection() as connection:
        programs = connection.execute('''
            SELECT e.id AS "enrollmentId", p.id AS "trainingProgramId",
              p.title, p.description, p.picture, p.archived, e.status, e."progressPct",
              e."enrolledAt", e."startedAt", e."completedAt", e."expiresAt",
              (SELECT count(*) FROM "Module" m WHERE m."trainingProgramId"=p.id) AS "moduleCount",
              (SELECT count(*) FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId"
                WHERE m."trainingProgramId"=p.id) AS "topicCount",
              (SELECT count(*) FROM "TopicProgress" t WHERE t."userId"=e."userId"
                AND t."trainingProgramId"=p.id AND t.status='COMPLETED') AS "topicsCompleted",
              c.serial AS "trainingCertificateSerial", c."issuedAt" AS "trainingCertificateIssuedAt"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
            LEFT JOIN LATERAL (SELECT serial, "issuedAt" FROM "TrainingCertificate"
              WHERE "userId"=e."userId" AND "trainingProgramId"=p.id AND "revokedAt" IS NULL
              ORDER BY "issuedAt" DESC LIMIT 1) c ON true
            WHERE e."userId"=%s ORDER BY e."enrolledAt" DESC
        ''', (subject,)).fetchall()
        stats = connection.execute('''
            SELECT count(*) AS "totalTrainingPrograms",
              count(*) FILTER (WHERE status='ACTIVE') AS "inProgress",
              count(*) FILTER (WHERE status='COMPLETED') AS completed
            FROM "Enrollment" WHERE "userId"=%s
        ''', (subject,)).fetchone()
        stats.update(connection.execute('''
            SELECT
              (SELECT count(*) FROM "TrainingCertificate" WHERE "userId"=%s
                AND "revokedAt" IS NULL) AS "trainingCertificates",
              (SELECT round(COALESCE(sum("secondsWatched"),0)::numeric/3600,2)::float
                FROM "TopicProgress" WHERE "userId"=%s) AS "hoursWatched",
              (SELECT COALESCE(sum("secondsWatched"),0)::bigint
                FROM "TopicProgress" WHERE "userId"=%s) AS "secondsWatched",
              (SELECT max("createdAt") FROM "AppEvent" WHERE "userId"=%s) AS "lastActivityAt"
        ''', (subject, subject, subject, subject)).fetchone())
        resume = connection.execute('''
            SELECT p.id AS "trainingProgramId", p.title, p.picture, e."progressPct",
              t."topicId" AS "resumeTopicId", t.title AS "resumeTopicTitle",
              t."moduleTitle" AS "resumeModuleTitle", COALESCE(t."lastPositionSec",0) AS "lastPositionSec"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
            LEFT JOIN LATERAL (
              SELECT r."topicId", r."lastPositionSec", topic.title, m.title AS "moduleTitle"
              FROM "TopicProgress" r JOIN "Topic" topic ON topic.id=r."topicId"
              LEFT JOIN "Module" m ON m.id=topic."modulesId"
              WHERE r."userId"=e."userId" AND r."trainingProgramId"=p.id
              ORDER BY r."updatedAt" DESC LIMIT 1
            ) t ON true
            WHERE e."userId"=%s AND e.status='ACTIVE' AND NOT p.archived
              AND (e."expiresAt" IS NULL OR e."expiresAt">now())
            ORDER BY e."updatedAt" DESC LIMIT 1
        ''', (subject,)).fetchone()
        restricted = access_restricted(connection, subject)
        for program in programs:
            expired = program['expiresAt'] and program['expiresAt'] <= datetime.now(timezone.utc)
            program['accessRestricted'] = bool(program.pop('archived') or restricted or expired or program['status'] in ('EXPIRED', 'CANCELLED'))
        stats['inProgress'] = sum(p['status'] == 'ACTIVE' and not p['accessRestricted'] for p in programs)
        if restricted:
            resume = None
    return {'trainingPrograms': programs, 'stats': stats, 'resume': resume}


@router.get('/trainee/dashboard')
def trainee(principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    return trainee_dashboard(principal.subject)


class TraineeIdentity(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(min_length=1, max_length=500)
    email: str = Field(max_length=500)


@router.post('/trainee/identity', status_code=204)
def sync_trainee_identity(identity: TraineeIdentity,
        principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    with lms_connection() as connection:
        connection.execute('''
            INSERT INTO "User" (id, name, email) VALUES (%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, email=EXCLUDED.email
        ''', (principal.subject, identity.name, identity.email))
        connection.execute('''
            UPDATE "User" SET "traineeId"='FSI' || nextval('trainee_id_sequence')::text
            WHERE id=%s AND "traineeId" IS NULL
        ''', (principal.subject,))


def trainee_progress(subject: str, program_id: int):
    with lms_connection() as connection:
        if access_restricted(connection, subject):
            return None
        enrollment = connection.execute('''
            SELECT e.status, e."progressPct", e."completedAt", p.id AS "trainingProgramId",
              p.title, p.description, p."modulesOrder"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"
            WHERE e."userId"=%s AND p.id=%s AND e.status IN ('ACTIVE','COMPLETED')
              AND (e."expiresAt" IS NULL OR e."expiresAt" > now())
        ''', (subject, program_id)).fetchone()
        if not enrollment:
            return None
        modules = connection.execute('SELECT id,title FROM "Module" WHERE "trainingProgramId"=%s', (program_id,)).fetchall()
        topics = connection.execute('''SELECT t.id,t.title,t."modulesId" AS "moduleId"
            FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId" WHERE m."trainingProgramId"=%s''', (program_id,)).fetchall()
        progress = connection.execute('''SELECT "topicId", status, "secondsWatched"
            FROM "TopicProgress" WHERE "userId"=%s AND "trainingProgramId"=%s''', (subject, program_id)).fetchall()
        certificate = connection.execute('''SELECT serial FROM "TrainingCertificate"
            WHERE "userId"=%s AND "trainingProgramId"=%s AND "revokedAt" IS NULL LIMIT 1''', (subject, program_id)).fetchone()
    order = enrollment.pop('modulesOrder') or []
    modules.sort(key=lambda m: (0, order.index(m['id'])) if m['id'] in order else (1, m['id']))
    by_topic = {row['topicId']: row for row in progress}
    for module in modules:
        module['topics'] = []
        for topic in topics:
            if topic['moduleId'] != module['id']:
                continue
            row = by_topic.get(topic['id'])
            module['topics'].append(dict(id=topic['id'], title=topic['title'],
                completed=bool(row and row['status'] == 'COMPLETED'), started=row is not None,
                secondsWatched=row['secondsWatched'] if row else 0))
        count = len(module['topics'])
        completed = sum(t['completed'] for t in module['topics'])
        module.update(topicCount=count, completedCount=completed,
            allComplete=count > 0 and completed == count, inProgress=0 < completed < count)
    count = sum(m['topicCount'] for m in modules)
    completed = sum(m['completedCount'] for m in modules)
    import math
    enrollment.update(modules=modules, topicCount=count, topicsCompleted=completed,
        topicsRemaining=max(count-completed, 0),
        hoursWatched=math.floor(sum(p['secondsWatched'] for p in progress)/36+0.5)/100,
        trainingCertificateSerial=certificate['serial'] if certificate else None,
        nextTopicId=next((t['id'] for m in modules for t in m['topics'] if not t['completed']), None))
    return enrollment


@router.get('/trainee/training-programs/{program_id}/progress')
def progress(program_id: int, principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    return trainee_progress(principal.subject, program_id)
