from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from .auth import Principal, authenticate, require_permission
from .database import lms_connection
from .trainer_scope import Editor, course_editor, log_change

router = APIRouter(prefix='/api/lms/training-programs', tags=['Training programs'])


@router.get('/list', dependencies=[Depends(require_permission('admin:dashboards'))])
def list_programs():
    with lms_connection() as db:
        return db.execute('SELECT id,title FROM "TrainingProgram"').fetchall()


class ModuleOrder(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: int = Field(ge=0, strict=True)
    destination: int = Field(ge=0, strict=True)
    trainingProgramId: int = Field(gt=0)


@router.post('/module-order')
def reorder_modules(body: ModuleOrder, principal: Editor):
    with lms_connection() as db:
        row = db.execute('SELECT "modulesOrder" FROM "TrainingProgram" WHERE id=%s FOR UPDATE',
            (body.trainingProgramId,)).fetchone()
        if not row:
            raise HTTPException(404, 'Training program not found')
        role = course_editor(db, principal, body.trainingProgramId)
        order = list(row['modulesOrder'] or [])
        if max(body.source, body.destination) >= len(order):
            raise HTTPException(400, 'Invalid source or destination')
        order.insert(body.destination, order.pop(body.source))
        db.execute('UPDATE "TrainingProgram" SET "modulesOrder"=%s,"updatedAt"=now() WHERE id=%s',
            (order, body.trainingProgramId))
        log_change(db, principal, role, 'Course modules reordered', dict(courseId=body.trainingProgramId))
    return {'message': 'Training Program updated'}


@router.patch('/{program_id}/archive', dependencies=[Depends(require_permission('update:training-programs'))], status_code=204)
def toggle_archive(program_id: int):
    with lms_connection() as db:
        row = db.execute('''UPDATE "TrainingProgram" SET archived=NOT archived,"updatedAt"=now()
            WHERE id=%s RETURNING id''', (program_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Training program not found')
