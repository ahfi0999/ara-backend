"""Read-only potential batch overlap checks; LMS has date ranges, not session times."""
from itertools import combinations
from typing import Annotated, Literal
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from .auth import require_permission
from .database import lms_connection

router = APIRouter(prefix='/api/lms/admin', tags=['Assignment planning'],
    dependencies=[Depends(require_permission('admin:dashboards'))])
Identifier = Annotated[int, Field(gt=0, strict=True)]


class AssignmentPreview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1, max_length=255)
    role: Literal['trainer', 'trainee']
    trainingProgramIds: list[Identifier] = Field(default_factory=list, max_length=200)
    trainingBatchIds: list[Identifier] = Field(default_factory=list, max_length=200)
    replacingEnrollmentId: Identifier | None = None


def potential_overlaps(rows):
    warnings = []
    dated = [r for r in rows if r['startDate'] and r['endDate']]
    for left, right in combinations(dated, 2):
        if left['startDate'] <= right['endDate'] and right['startDate'] <= left['endDate']:
            warnings.append(f"{left['name']} and {right['name']} have overlapping date ranges.")
    missing = [r['name'] for r in rows if not r['startDate'] or not r['endDate']]
    if missing:
        warnings.append('Dates are missing for: ' + ', '.join(missing) + '. Check the timetable manually.')
    return warnings


@router.post('/assignment-warnings')
def assignment_warnings(body: AssignmentPreview):
    with lms_connection() as db:
        rows = db.execute('''SELECT DISTINCT b.id,b.name,b."startDate",b."endDate"
            FROM "TrainingBatch" b WHERE b.status IN ('UPCOMING','RUNNING') AND (
              b.id=ANY(%s::int[]) OR
              (%s='trainer' AND b."trainingProgramId"=ANY(%s::int[])) OR
              (%s='trainee' AND EXISTS (SELECT 1 FROM "Enrollment" e
                WHERE e."trainingBatchId"=b.id AND e."userId"=%s
                AND (%s::int IS NULL OR e.id<>%s)
                AND e.status IN ('ACTIVE','COMPLETED') AND (e."expiresAt" IS NULL OR e."expiresAt">now())))
            ) ORDER BY b.id''', (body.trainingBatchIds, body.role, body.trainingProgramIds,
                body.role, body.userId, body.replacingEnrollmentId, body.replacingEnrollmentId)).fetchall()
    warnings = potential_overlaps(rows)
    return {'warnings': warnings[:50], 'total': len(warnings),
        'basis': 'Date-range check only. Confirm actual session times before assigning; warnings do not block saving.'}
