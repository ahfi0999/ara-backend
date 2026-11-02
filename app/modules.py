from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, AnyHttpUrl, field_validator
from .auth import Principal, authenticate, require_permission
from .database import lms_connection
from .storage import remove_stored_files
from .trainer_scope import Editor, course_editor, log_change

# Admins edit every course; trainers edit only courses assigned to them (see trainer_scope).
router = APIRouter(prefix='/api/lms/modules', tags=['Course modules'])


class ModuleCreate(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    trainingProgramId: int = Field(gt=0)


class TopicInput(BaseModel):
    id: int | None = Field(default=None, gt=0)
    title: str = Field(min_length=1)
    videoLink: AnyHttpUrl | None = None

    @field_validator('videoLink', mode='before')
    @classmethod
    def empty_video(cls, value):
        return None if value == '' else value


class ModuleUpdate(BaseModel):
    title: str = Field(min_length=1)
    trainingProgramId: int = Field(gt=0)
    topics: list[TopicInput] = Field(min_length=1, max_length=20)


@router.post('', status_code=201)
def create_module(body: ModuleCreate, principal: Editor):
    with lms_connection() as db:
        program = db.execute('SELECT id FROM "TrainingProgram" WHERE id=%s FOR UPDATE', (body.trainingProgramId,)).fetchone()
        if not program:
            raise HTTPException(404, 'Training program not found')
        role = course_editor(db, principal, body.trainingProgramId)
        module = db.execute('''INSERT INTO "Module" (title,"trainingProgramId","updatedAt")
            VALUES (%s,%s,now()) RETURNING *''', (body.title, body.trainingProgramId)).fetchone()
        db.execute('''UPDATE "TrainingProgram" SET "modulesOrder"=array_append(COALESCE("modulesOrder",ARRAY[]::int[]),%s),
            "updatedAt"=now() WHERE id=%s''', (module['id'], body.trainingProgramId))
        log_change(db, principal, role, 'Course module added',
            dict(courseId=body.trainingProgramId, moduleId=module['id'], title=body.title))
    return module


def lock_module(db, module_id: int):
    # Match the create/reorder lock order: parent first, then child.
    parent = db.execute('SELECT "trainingProgramId" FROM "Module" WHERE id=%s', (module_id,)).fetchone()
    if not parent:
        raise HTTPException(404, 'Module not found')
    db.execute('SELECT id FROM "TrainingProgram" WHERE id=%s FOR UPDATE', (parent['trainingProgramId'],)).fetchone()
    module = db.execute('SELECT id,"trainingProgramId" FROM "Module" WHERE id=%s FOR UPDATE', (module_id,)).fetchone()
    if not module:
        raise HTTPException(404, 'Module not found')
    return module


def delete_topics(db, ids: list[int]):
    if not ids:
        return []
    files = db.execute('DELETE FROM "Attachment" WHERE "topicId"=ANY(%s) RETURNING file', (ids,)).fetchall()
    db.execute('DELETE FROM "TopicProgress" WHERE "topicId"=ANY(%s)', (ids,))
    db.execute('DELETE FROM "Topic" WHERE id=ANY(%s)', (ids,))
    return [f['file'] for f in files]


# Deleting a module also removes trainee progress on its lessons, so it stays admin-only.
@router.delete('/{module_id}', dependencies=[Depends(require_permission('update:training-programs'))])
def delete_module(module_id: int):
    with lms_connection() as db:
        module = lock_module(db, module_id)
        topics = db.execute('SELECT id FROM "Topic" WHERE "modulesId"=%s', (module_id,)).fetchall()
        files = delete_topics(db, [t['id'] for t in topics])
        db.execute('DELETE FROM "Module" WHERE id=%s', (module_id,))
        db.execute('''UPDATE "TrainingProgram" SET "modulesOrder"=array_remove("modulesOrder",%s),"updatedAt"=now()
            WHERE id=%s''', (module_id, module['trainingProgramId']))
    remove_stored_files(files)
    return {'message': 'Module deleted'}


@router.put('/{module_id}')
def update_module(module_id: int, body: ModuleUpdate, principal: Editor):
    with lms_connection() as db:
        module = lock_module(db, module_id)
        if module['trainingProgramId'] != body.trainingProgramId:
            raise HTTPException(400, 'Module does not belong to this training program')
        role = course_editor(db, principal, module['trainingProgramId'])
        existing = {t['id'] for t in db.execute('SELECT id FROM "Topic" WHERE "modulesId"=%s', (module_id,)).fetchall()}
        retained = [t.id for t in body.topics if t.id is not None]
        if len(set(retained)) != len(retained) or not set(retained).issubset(existing):
            raise HTTPException(400, 'Invalid topic identifiers for this module')
        if role == 'trainer' and existing - set(retained):
            # Removing a lesson deletes trainee progress on it; only an admin may do that.
            raise HTTPException(403, 'Only an admin can remove existing lessons')
        files = delete_topics(db, list(existing - set(retained)))
        db.execute('UPDATE "Module" SET title=%s,"updatedAt"=now() WHERE id=%s', (body.title, module_id))
        for topic in body.topics:
            video = str(topic.videoLink) if topic.videoLink else None
            if topic.id is None:
                db.execute('INSERT INTO "Topic" (title,"videoLink","modulesId") VALUES (%s,%s,%s)', (topic.title, video, module_id))
            else:
                db.execute('UPDATE "Topic" SET title=%s,"videoLink"=%s WHERE id=%s AND "modulesId"=%s', (topic.title, video, topic.id, module_id))
        log_change(db, principal, role, 'Course module updated',
            dict(courseId=module['trainingProgramId'], moduleId=module_id, title=body.title, lessons=len(body.topics)))
    remove_stored_files(files)
    return {'message': 'Module updated'}
