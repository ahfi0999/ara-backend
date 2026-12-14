import re
from typing import Annotated
from urllib.parse import urlencode
from fastapi import APIRouter, Depends, Query
from .auth import require_permission
from .database import lms_connection
from .user_directory import directory, filter_users

router = APIRouter(prefix='/api/lms/admin', tags=['Admin search'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


# The batch ID people see, e.g. ARA-B12 (also typed as [ARA-B12], ARAB12 or B12).
BATCH_ID = re.compile(r'^\[?\s*(?:ARA-?)?B\s*(\d{1,9})\s*\]?$', re.IGNORECASE)


def batch_code(batch_id):
    return f'ARA-B{batch_id}'


def like_literal(value):
    return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


@router.get('/search')
def search(q: Annotated[str, Query(min_length=2, max_length=120)], limit: Annotated[int, Query(ge=1, le=10)] = 5):
    term = q.strip()
    groups = {k: [] for k in ('trainees', 'trainers', 'batches', 'courses')}
    if len(term) < 2:
        return {'groups': groups, 'hasMore': {k: False for k in groups}}
    users, _ = directory()
    for category, role in [('trainees', 'trainee'), ('trainers', 'trainer')]:
        for user in filter_users(users, term, role)[:limit + 1]:
            href = '/admin/trainee-directory?' + urlencode({'search': user['id']}) if role == 'trainee' else '/admin/trainers?' + urlencode({'userId': user['id']})
            groups[category].append(dict(id=user['id'], label=user['name'], detail=user['email'], href=href))
    pattern = like_literal(term)
    with lms_connection() as db:
        courses = db.execute('''SELECT id,title,archived FROM "TrainingProgram"
            WHERE title ILIKE %s OR id::text ILIKE %s ORDER BY lower(title),id LIMIT %s''', (pattern, pattern, limit + 1)).fetchall()
        code = BATCH_ID.match(term)
        if code:
            batches = db.execute('''SELECT b.id,b.name,p.title FROM "TrainingBatch" b
                JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
                WHERE b.id=%s LIMIT %s''', (int(code[1]), limit + 1)).fetchall()
        else:
            batches = db.execute('''SELECT b.id,b.name,p.title FROM "TrainingBatch" b
                JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
                WHERE b.name ILIKE %s OR b.id::text ILIKE %s OR p.title ILIKE %s
                ORDER BY lower(b.name),b.id LIMIT %s''', (pattern, pattern, pattern, limit + 1)).fetchall()
    groups['courses'] = [dict(id=str(p['id']), label=p['title'], detail='Archived course' if p['archived'] else 'Course',
        href=f"/admin/training-programs/{p['id']}") for p in courses]
    groups['batches'] = [dict(id=str(b['id']), label=b['name'], detail=f"{batch_code(b['id'])} · {b['title']}",
        href='/admin/batches?' + urlencode({'batchId': b['id']})) for b in batches]
    return {'groups': {k: rows[:limit] for k, rows in groups.items()}, 'hasMore': {k: len(rows)>limit for k, rows in groups.items()}}


@router.get('/batches')
def batches():
    with lms_connection() as db:
        return db.execute('''SELECT b.id,b.name,b.status,p.title AS "courseTitle",p.id AS "courseId",
            (SELECT count(*) FROM "Enrollment" e WHERE e."trainingBatchId"=b.id) AS enrolled
            FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
            ORDER BY b.id DESC''').fetchall()
