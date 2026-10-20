"""Actionable LMS alerts; bounded detail lists with exact totals."""
from urllib.parse import urlencode
from fastapi import APIRouter, Depends
from .auth import require_permission
from .database import lms_connection
from .user_directory import directory, filter_users

router = APIRouter(prefix='/api/lms/admin', tags=['Dashboard alerts'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


@router.get('/dashboard-alerts')
def dashboard_alerts():
    users, _ = directory()
    trainers = filter_users(users, role='trainer')
    trainees = {u['id'] for u in filter_users(users, role='trainee')}
    with lms_connection() as db:
        assigned = {r['trainerId'] for r in db.execute('SELECT DISTINCT "trainerId" FROM "TrainerBatchAssignment"').fetchall()}
        expiring = db.execute('''SELECT u.id,u.name,u.email,min(e."expiresAt") AS "expiresAt"
            FROM "Enrollment" e JOIN "User" u ON u.id=e."userId"
            WHERE e."userId"=ANY(%s::text[]) AND e.status IN ('ACTIVE','COMPLETED')
            AND e."expiresAt">now() AND e."expiresAt"<=now()+interval '7 days'
            GROUP BY u.id,u.name,u.email ORDER BY min(e."expiresAt"),u.id''', (list(trainees),)).fetchall()
        upcoming = db.execute('''SELECT id,name,"startDate" FROM "TrainingBatch"
            WHERE status='UPCOMING' AND "startDate">=CURRENT_DATE
            AND "startDate"<CURRENT_DATE+interval '30 days' ORDER BY "startDate",id''').fetchall()
    unassigned = [u for u in trainers if u['id'] not in assigned]
    return {'groups': [
        {'title': 'Trainees expiring within 7 days', 'count': len(expiring),
         'items': [{'label': r['name'], 'detail': r['expiresAt'].date().isoformat(),
            'href': '/admin/trainees/manage-user?' + urlencode({'email': r['email']})} for r in expiring[:5]]},
        {'title': 'Trainers without a batch', 'count': len(unassigned),
         'items': [{'label': r['name'], 'detail': r['status'],
            'href': '/admin/trainers?' + urlencode({'userId': r['id']})} for r in unassigned[:5]]},
        {'title': 'Batches starting within 30 days', 'count': len(upcoming),
         'items': [{'label': r['name'], 'detail': r['startDate'].date().isoformat(),
            'href': '/admin/batches?' + urlencode({'batchId': r['id']})} for r in upcoming[:5]]},
    ]}
