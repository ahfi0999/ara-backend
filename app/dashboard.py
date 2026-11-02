import math
from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from .auth import require_permission
from .database import lms_connection
from .identity_admin import management_get
from .dashboard_overview import overview

router = APIRouter(prefix='/api/lms/admin', tags=['LMS administration'],
                   dependencies=[Depends(require_permission('admin:dashboards'))])


def js_round(value):
    return math.floor(value + 0.5)


def trend(current, previous):
    if previous == 0:
        return None
    pct = (current - previous) / previous * 100
    return {'pct': abs(js_round(pct * 10) / 10), 'up': pct >= 0}


@router.get('/dashboard')
def dashboard():
    with lms_connection() as db:
        def scalar(sql):
            return next(iter(db.execute(sql).fetchone().values()))
        users = scalar('SELECT count(*) FROM "User"')
        old_users = scalar('SELECT count(DISTINCT "userId") FROM "Enrollment" WHERE "enrolledAt" < now() - interval \'30 days\'')
        active = scalar('SELECT count(DISTINCT "userId") FROM "AppEvent" WHERE "createdAt" >= now() - interval \'30 days\'')
        previous_active = scalar('SELECT count(DISTINCT "userId") FROM "AppEvent" WHERE "createdAt" >= now() - interval \'60 days\' AND "createdAt" < now() - interval \'30 days\'')
        enrollment = db.execute('''SELECT count(*) AS total,
            count(*) FILTER (WHERE status = 'ACTIVE') AS active,
            count(*) FILTER (WHERE status = 'COMPLETED') AS completed,
            count(*) FILTER (WHERE status = 'EXPIRED') AS expired,
            count(*) FILTER (WHERE status = 'CANCELLED') AS cancelled,
            count(*) FILTER (WHERE "enrolledAt" >= now() - interval '7 days') AS week,
            count(*) FILTER (WHERE "enrolledAt" >= now() - interval '14 days' AND "enrolledAt" < now() - interval '7 days') AS previous_week,
            count(*) FILTER (WHERE "completedAt" >= now() - interval '7 days') AS completed_week,
            count(*) FILTER (WHERE "completedAt" >= now() - interval '14 days' AND "completedAt" < now() - interval '7 days') AS completed_previous,
            count(*) FILTER (WHERE status = 'ACTIVE' AND "expiresAt" BETWEEN now() AND now() + interval '7 days') AS expiring
            FROM "Enrollment"''').fetchone()
        certificates = db.execute('''SELECT count(*) AS total,
            count(*) FILTER (WHERE "issuedAt" >= now() - interval '7 days') AS week,
            count(*) FILTER (WHERE "issuedAt" >= now() - interval '14 days' AND "issuedAt" < now() - interval '7 days') AS previous
            FROM "TrainingCertificate" WHERE "revokedAt" IS NULL''').fetchone()
        programs = db.execute('SELECT count(*) FILTER (WHERE NOT archived) AS published, count(*) FILTER (WHERE archived) AS drafts FROM "TrainingProgram"').fetchone()
        monthly = db.execute('''SELECT to_char(month, 'Mon') AS label, count(e.id) AS count
            FROM generate_series(date_trunc('month', now() AT TIME ZONE 'UTC') - interval '11 months',
              date_trunc('month', now() AT TIME ZONE 'UTC'), interval '1 month') month
            LEFT JOIN "Enrollment" e ON e."enrolledAt" >= month AND e."enrolledAt" < month + interval '1 month'
            GROUP BY month ORDER BY month''').fetchall()
        activity = db.execute('''SELECT e.id, e."userId", u.name, u.email,
            p.id AS "trainingProgramId", p.title AS "trainingProgramTitle", e.status,
            e."progressPct", e."enrolledAt", e."completedAt"
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id = e."trainingProgramId"
            LEFT JOIN "User" u ON u.id = e."userId" ORDER BY e."enrolledAt" DESC LIMIT 8''').fetchall()
    total = enrollment['total']
    breakdown = {key: {'count': enrollment[key], 'pct': js_round(enrollment[key] / total * 100) if total else 0}
                 for key in ['active', 'completed', 'expired', 'cancelled']}
    breakdown.update(total=total, completionRate=js_round(enrollment['completed'] / total * 1000) / 10 if total else None)
    stats = dict(totalTrainees=users, activeTrainees=active, enrolledThisWeek=enrollment['week'],
                 completions=enrollment['completed'], trainingCertificatesIssued=certificates['total'],
                 expiringSoon=enrollment['expiring'], totalTrainingPrograms=programs['published'],
                 trends=dict(totalTrainees=trend(users, old_users), activeTrainees=trend(active, previous_active),
                    enrolledThisWeek=trend(enrollment['week'], enrollment['previous_week']),
                    completions=trend(enrollment['completed_week'], enrollment['completed_previous']),
                    trainingCertificatesIssued=trend(certificates['week'], certificates['previous'])))
    return dict(stats=stats, overview=overview(), breakdown=breakdown, monthly=monthly, activity=activity, draftTrainingPrograms=programs['drafts'])


def format_date(value):
    return f'{value:%b} {value.day}, {value.year}'


@router.get('/home')
def admin_home():
    data = dashboard()
    roles = management_get('roles', {'per_page': 100})
    admin_role = next((r for r in roles if r.get('name', '').lower() in ('admin', 'administrator')), None)
    admin_ids = set()
    if admin_role:
        for page in range(1000):
            users = management_get(f"roles/{admin_role['id']}/users", {'page': page, 'per_page': 100})
            admin_ids.update(user['user_id'] for user in users)
            if len(users) < 100:
                break
    users = management_get('users', {'sort': 'created_at:1', 'per_page': 50})
    with lms_connection() as db:
        enrollments = db.execute('''SELECT e."userId", e."expiresAt", p.title
            FROM "Enrollment" e JOIN "TrainingProgram" p ON p.id=e."trainingProgramId"''').fetchall()
    now = datetime.now(timezone.utc)
    expiring = []
    for user in users:
        if user['user_id'] in admin_ids:
            continue
        mine = [e for e in enrollments if e['userId'] == user['user_id']]
        expiry = min((e['expiresAt'].replace(tzinfo=timezone.utc) for e in mine if e['expiresAt']), default=None)
        remaining = math.ceil((expiry - now).total_seconds()/86400) if expiry else None
        created = datetime.fromisoformat(user['created_at'].replace('Z', '+00:00'))
        expiring.append(dict(id=user['user_id'], name=user.get('name') or 'Unknown',
            email=user.get('email') or 'N/A', createdAt=format_date(created),
            expirationDate=format_date(expiry) if expiry else 'No expiry set', daysRemaining=remaining,
            isExpired=remaining is not None and remaining <= 0,
            enrolledTrainingPrograms=[e['title'] for e in mine], isBlocked=bool(user.get('blocked'))))
    expiring.sort(key=lambda row: (row['daysRemaining'] is None, row['daysRemaining'] or 0))
    activity_keys = ('id', 'name', 'email', 'userId', 'trainingProgramTitle', 'enrolledAt')
    return dict(stats=data['stats'], overview=data['overview'], totalTrainingPrograms=data['stats']['totalTrainingPrograms'],
        expiringUsers=expiring[:10], recentEnrollments=[{k: row[k] for k in activity_keys} for row in data['activity'][:4]])
