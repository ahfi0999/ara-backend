"""Read-only aggregates for the four-section administrator dashboard."""
from datetime import datetime, timezone
from .database import lms_connection
from .identity_admin import management_list, trainee_users


def overview():
    # Identity roles, rather than the mixed-role local User mirror, define trainees.
    ids = sorted({u['user_id'] for u in trainee_users()})
    blocked = {u['user_id'] for u in management_list('users', {
        'q': 'blocked:true', 'search_engine': 'v3', 'fields': 'user_id',
        'include_fields': 'true',
    })}
    eligible = [user_id for user_id in ids if user_id not in blocked]
    roles = management_list('roles')
    trainer_ids = sorted({u['user_id'] for role in roles if role.get('name') == 'trainer'
        for u in management_list(f"roles/{role['id']}/users")})
    eligible_trainers = [user_id for user_id in trainer_ids if user_id not in blocked]
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    with lms_connection() as db:
        held = {r['userId'] for r in db.execute('''SELECT "userId" FROM "TraineeAccessState"
            WHERE "manualHold" OR "identityBlocked"''').fetchall()}
        eligible = [uid for uid in eligible if uid not in held]
        trainees = db.execute('''SELECT
            count(DISTINCT "userId") FILTER (WHERE "userId"=ANY(%s::text[])
                AND status='ACTIVE' AND ("expiresAt" IS NULL OR "expiresAt">%s)) AS active,
            count(DISTINCT "userId") FILTER (WHERE "enrolledAt">=%s AND "enrolledAt"<%s
                AND "enrolledAt"<=%s) AS enrolled,
            count(DISTINCT "userId") FILTER (WHERE status IN ('ACTIVE','COMPLETED')
                AND "expiresAt">=%s AND "expiresAt"<%s) AS expiring
            FROM "Enrollment" WHERE "userId"=ANY(%s::text[])''',
            (eligible, now, start, end, now, start, end, ids)).fetchone()
        batches = db.execute('''SELECT count(*) AS total,
            count(*) FILTER (WHERE status='RUNNING') AS ongoing,
            count(*) FILTER (WHERE status='UPCOMING') AS upcoming,
            count(*) FILTER (WHERE status='COMPLETED') AS completed
            FROM "TrainingBatch"''').fetchone()
        trainers = db.execute('''SELECT
            count(*) FILTER (WHERE active AND "userId"=ANY(%s::text[])) AS active,
            count(*) FILTER (WHERE EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a
                WHERE a."trainerId"=t."userId")) AS assigned
            FROM "TrainerProfile" t WHERE "userId"=ANY(%s::text[])''',
            (eligible_trainers, trainer_ids)).fetchone()
        courses = db.execute('''SELECT count(*) AS total,
            count(*) FILTER (WHERE NOT archived) AS active,
            count(*) FILTER (WHERE NOT archived) AS live,
            count(*) FILTER (WHERE NOT archived AND EXISTS (
                SELECT 1 FROM "TrainingBatch" b
                WHERE b."trainingProgramId"=p.id AND b.status='RUNNING')) AS running,
            count(*) FILTER (WHERE NOT archived AND EXISTS (
                SELECT 1 FROM "TrainingBatch" b
                WHERE b."trainingProgramId"=p.id AND b.status='UPCOMING')) AS upcoming,
            count(*) FILTER (WHERE archived) AS archived,
            count(*) FILTER (WHERE EXISTS (SELECT 1 FROM "Enrollment" e
                WHERE e."trainingProgramId"=p.id AND e.status IN ('ACTIVE','COMPLETED')))
                AS enrolled
            FROM "TrainingProgram" p''').fetchone()
    return {
        'asOf': now.isoformat(), 'month': start.strftime('%B %Y'), 'timezone': 'UTC',
        'trainee': {'total': len(ids), **trainees},
        'trainer': {'metricsConfirmed': True, 'total': len(trainer_ids), **trainers,
            'unassigned': len(trainer_ids) - trainers['assigned']},
        'batch': batches, 'course': courses,
    }
