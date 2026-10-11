from fastapi import APIRouter, Depends
from .auth import require_permission
from .database import lms_connection

router = APIRouter(prefix='/api/lms/admin', tags=['LMS administration'],
                   dependencies=[Depends(require_permission('admin:dashboards'))])


@router.get('/training-programs')
def training_programs():
    """Same fields and rounding as getTrainingProgramAdminList, without ORM joins inflating counts."""
    with lms_connection() as db:
        return db.execute('''
            SELECT p.id, p.title, p.archived, p."updatedAt",
              (SELECT count(*) FROM "Module" m WHERE m."trainingProgramId" = p.id) AS "moduleCount",
              (SELECT count(*) FROM "Enrollment" e WHERE e."trainingProgramId" = p.id) AS enrolled,
              (SELECT count(*) FROM "Enrollment" e WHERE e."trainingProgramId" = p.id
                AND e.status = 'COMPLETED') AS completions,
              COALESCE((SELECT round(avg(e."progressPct"))::int FROM "Enrollment" e
                WHERE e."trainingProgramId" = p.id), 0) AS "avgProgress"
            FROM "TrainingProgram" p ORDER BY p."updatedAt" DESC
        ''').fetchall()
