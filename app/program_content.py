from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from .auth import Principal, authenticate, require_permission
from .database import lms_connection
from .trainee_access import access_restricted

router = APIRouter(prefix='/api/lms/training-programs', tags=['Training content'])


@router.get('/topic/{topic_id}/destination')
def topic_destination(topic_id: int, principal: Annotated[Principal, Depends(authenticate)]):
    with lms_connection() as db:
        row = db.execute('SELECT m."trainingProgramId" AS id FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId" WHERE t.id=%s', (topic_id,)).fetchone()
        return {'programId': row['id'] if row and can_read_program(db, principal, row['id']) else None}


@router.get('/certificate-options')
def certificate_options(principal: Annotated[Principal, Depends(require_permission('read:my-training'))]):
    with lms_connection() as db:
        rows = db.execute('''SELECT id,title FROM "TrainingProgram" p WHERE NOT archived AND (
            %s=ANY(users) OR EXISTS (SELECT 1 FROM "Enrollment" e WHERE e."trainingProgramId"=p.id AND e."userId"=%s))
            ORDER BY title''', (principal.subject, principal.subject)).fetchall()
        return [p for p in rows if can_read_program(db, principal, p['id'])]


def can_read_program(db, principal: Principal, program_id: int):
    if 'admin:dashboards' in principal.permissions:
        return True
    if access_restricted(db, principal.subject):
        return False
    if not db.execute('SELECT 1 FROM "TrainingProgram" WHERE id=%s AND NOT archived', (program_id,)).fetchone():
        return False
    if 'read:assigned-training' in principal.permissions:
        assigned = db.execute('''SELECT 1 FROM "TrainerProfile" t
            WHERE t."userId"=%s AND t.active AND (
              EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a
                WHERE a."trainerId"=t."userId" AND a."trainingProgramId"=%s)
              OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a JOIN "TrainingBatch" b ON b.id=a."trainingBatchId"
                WHERE a."trainerId"=t."userId" AND b."trainingProgramId"=%s))
        ''', (principal.subject, program_id, program_id)).fetchone()
        if assigned:
            return True
    if 'read:my-training' not in principal.permissions:
        return False
    # An existing cancelled/expired enrollment overrides legacy array membership.
    return bool(db.execute('''SELECT 1 FROM "TrainingProgram" p WHERE p.id=%s AND (
        EXISTS (SELECT 1 FROM "Enrollment" e WHERE e."trainingProgramId"=p.id AND e."userId"=%s
          AND e.status IN ('ACTIVE','COMPLETED') AND (e."expiresAt" IS NULL OR e."expiresAt">now()))
        OR (%s=ANY(p.users) AND NOT EXISTS (SELECT 1 FROM "Enrollment" e
          WHERE e."trainingProgramId"=p.id AND e."userId"=%s)))
    ''', (program_id, principal.subject, principal.subject, principal.subject)).fetchone())


def read_content(db, program_id: int, subject: str | None = None):
    program = db.execute('''SELECT id,title,description,picture,"liveLink",archived,"contentLink","modulesOrder","resumeFiles"
        FROM "TrainingProgram" WHERE id=%s''', (program_id,)).fetchone()
    if not program:
        return None
    modules = db.execute('SELECT id,title,"updatedAt" FROM "Module" WHERE "trainingProgramId"=%s', (program_id,)).fetchall()
    order = {module_id: index for index, module_id in enumerate(program['modulesOrder'] or [])}
    modules.sort(key=lambda module: (order.get(module['id'], len(order)), module['id']))
    topics = db.execute('''SELECT t.id,t.title,t."videoLink",t."modulesId" FROM "Topic" t
        JOIN "Module" m ON m.id=t."modulesId" WHERE m."trainingProgramId"=%s''', (program_id,)).fetchall()
    files = db.execute('''SELECT a.id,a.title,a.description,a.file,a."topicId",a."resourceFilesTrainingProgramId",a."projectFilesTrainingProgramId"
        FROM "Attachment" a WHERE a."resourceFilesTrainingProgramId"=%s OR a."projectFilesTrainingProgramId"=%s
        OR a."topicId" IN (SELECT t.id FROM "Topic" t JOIN "Module" m ON m.id=t."modulesId" WHERE m."trainingProgramId"=%s)
    ''', (program_id, program_id, program_id)).fetchall()
    def file_shape(row):
        return {k: row[k] for k in ('id', 'title', 'description', 'file')}
    program['resourceFiles'] = [file_shape(f) for f in files if f['resourceFilesTrainingProgramId'] == program_id]
    program['projectFiles'] = [file_shape(f) for f in files if f['projectFilesTrainingProgramId'] == program_id]
    for module in modules:
        module['topics'] = [dict(id=t['id'], title=t['title'], videoLink=t['videoLink'],
            attachments=[file_shape(f) for f in files if f['topicId'] == t['id']])
            for t in sorted(topics, key=lambda topic: topic['id']) if t['modulesId'] == module['id']]
        if subject is None:
            module['_count'] = {'topics': len(module['topics'])}
        else:
            module.pop('updatedAt')
    program['modules'] = modules
    if subject is None:
        program.pop('resumeFiles')
    else:
        tasks = db.execute('''SELECT t.id,a.id AS "attachmentId",a.title,a.description,a.file
            FROM "TrainingTask" t JOIN "Attachment" a ON a.id=t."attachmentId"
            WHERE t."trainingProgramId"=%s AND t."user"=%s''', (program_id, subject)).fetchall()
        program['trainingTasks'] = [dict(id=t['id'], attachment=dict(id=t['attachmentId'],
            title=t['title'], description=t['description'], file=t['file'])) for t in tasks]
        last = db.execute('''SELECT r."topicId" FROM "TopicProgress" r JOIN "Topic" t ON t.id=r."topicId"
            JOIN "Module" m ON m.id=t."modulesId" WHERE r."userId"=%s AND m."trainingProgramId"=%s
            ORDER BY r."updatedAt" DESC LIMIT 1''', (subject, program_id)).fetchone()
        program['resumeTopicId'] = last['topicId'] if last else None

    return program


@router.get('/{program_id}/admin-content')
def admin_content(program_id: int, principal: Annotated[Principal, Depends(authenticate)]):
    # The editing view: admins with full course rights, or a trainer assigned to this course.
    from .trainer_scope import course_editor
    with lms_connection() as db:
        if not all(p in principal.permissions for p in
                   ('read:training-programs', 'update:training-programs', 'create:training-programs'))                 and 'admin:dashboards' not in principal.permissions:
            if 'read:assigned-training' not in principal.permissions:
                raise HTTPException(403, 'Insufficient permissions')
            course_editor(db, principal, program_id)
        return read_content(db, program_id)


@router.get('/{program_id}/content')
def training_content(program_id: int, principal: Annotated[Principal, Depends(authenticate)]):
    with lms_connection() as db:
        if not can_read_program(db, principal, program_id):
            return None
        published = db.execute('SELECT id FROM "TrainingProgram" WHERE id=%s AND NOT archived', (program_id,)).fetchone()
        return read_content(db, program_id, principal.subject) if published else None
