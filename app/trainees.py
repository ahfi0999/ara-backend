from fastapi import APIRouter, Depends
from .auth import require_permission
from .database import lms_connection
from .user_directory import directory, filter_users
from .user_directory import account_status, status_facts

router = APIRouter(prefix='/api/lms/admin', tags=['LMS administration'],
                   dependencies=[Depends(require_permission('admin:dashboards'))])


@router.get('/trainees')
def trainees():
    # Match existing role filtering and stable FSI identity repair; never include
    # all Auth0 accounts just because a local User mirror exists.
    all_users, _ = directory()
    users = filter_users(all_users, role='trainee')
    blocked = {u['id'] for u in users if u['blocked']}
    with lms_connection() as db:
        for user in users:
            db.execute('''INSERT INTO "User" (id, name, email) VALUES (%s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, email=EXCLUDED.email''',
                (user['id'], user.get('name') or user.get('email') or 'Trainee', user.get('email') or ''))
            db.execute('''UPDATE "User" SET "traineeId" = 'FSI' || nextval('trainee_id_sequence')::text
                WHERE id=%s AND "traineeId" IS NULL''', (user['id'],))
        rows = db.execute('''SELECT u.id, u."traineeId", u.name, u.email,
            COALESCE(e.enrolled, 0) AS enrolled, COALESCE(e.progress, 0) AS "progressPct",
            COALESCE(e.active, false) AS "hasActive",
            (SELECT count(*) FROM "TrainingCertificate" c WHERE c."userId"=u.id AND c."revokedAt" IS NULL) AS "trainingCertificates",
            (SELECT max(a."createdAt") FROM "AppEvent" a WHERE a."userId"=u.id) AS "lastActiveAt"
            FROM "User" u LEFT JOIN LATERAL (
              SELECT count(*) AS enrolled, round(avg("progressPct"))::int AS progress, bool_or(status='ACTIVE' AND ("expiresAt" IS NULL OR "expiresAt">now())) AS active
              FROM "Enrollment" WHERE "userId"=u.id
            ) e ON true WHERE u.id=ANY(%s) ORDER BY u.name ASC''',
            ([u['id'] for u in users],)).fetchall()
        facts, _ = status_facts(db, [u['id'] for u in users])
        for row in rows:
            row['status'] = account_status(row['id'] in blocked, ['trainee'], facts.get(row['id']))
            row['identityBlocked'] = row['id'] in blocked or bool((facts.get(row['id']) or {}).get('identityBlocked'))
        return rows
