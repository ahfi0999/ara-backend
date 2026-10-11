from fastapi import APIRouter, Depends
from .auth import require_permission
from .database import lms_connection

router = APIRouter(prefix='/api/lms', tags=['Reports'],
    dependencies=[Depends(require_permission('read:reports'))])


@router.get('/reports')
def reports():
    with lms_connection() as db:
        analytics = db.execute('''SELECT
            (SELECT round(COALESCE(sum("secondsWatched"),0)::numeric/3600,1)::float
              FROM "TopicProgress") AS "totalWatchHours",
            (SELECT count(*) FROM "TrainingCertificate" WHERE "revokedAt" IS NULL) AS "trainingCertificatesIssued",
            (SELECT count(DISTINCT "userId") FROM "AppEvent" WHERE "createdAt">=now()-interval '30 days') AS "activeLast30",
            (SELECT round(100.0 * count(*) FILTER (WHERE status='COMPLETED') / NULLIF(count(*),0),1)::float
              FROM "Enrollment") AS "completionRate"
        ''').fetchone()
        programs = db.execute('''SELECT p.id,p.title,
            (SELECT count(*) FROM "Enrollment" e WHERE e."trainingProgramId"=p.id) AS enrolled,
            (SELECT count(*) FROM "Enrollment" e WHERE e."trainingProgramId"=p.id AND e.status='COMPLETED') AS completions
            FROM "TrainingProgram" p WHERE NOT p.archived
        ''').fetchall()
    import math
    for program in programs:
        program['completionPct'] = math.floor(program['completions']/program['enrolled']*100+0.5) if program['enrolled'] else 0
    programs.sort(key=lambda p: (-p['completions'], -p['enrolled']))
    return {'analytics': analytics, 'trainingPrograms': programs[:5]}
