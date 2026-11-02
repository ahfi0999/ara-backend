"""Shared account activity, using the existing append-only access audit table."""
import json
from typing import Annotated
from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from .auth import require_permission
from .database import lms_connection

router = APIRouter(prefix='/api/lms/admin', tags=['Account activity'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


def record_activity(db, principal, user_id, action, detail, *, orm=False):
    # Never persist passwords, tokens, or full contact details in activity.
    if orm:
        db.execute(text('''INSERT INTO "TraineeAccessAudit" ("userId","actorId",action,detail)
            VALUES (:user,:actor,:action,CAST(:detail AS jsonb))'''),
            dict(user=user_id, actor=principal.subject, action=action, detail=json.dumps(detail, default=str)))
    else:
        db.execute('''INSERT INTO "TraineeAccessAudit" ("userId","actorId",action,detail)
            VALUES (%s,%s,%s,%s::jsonb)''',
            (user_id, principal.subject, action, json.dumps(detail, default=str)))


@router.get('/user-activity')
def user_activity(userId: Annotated[str, Query(min_length=1, max_length=255)],
                  before: Annotated[int | None, Query(gt=0)] = None):
    with lms_connection() as db:
        rows = db.execute('''SELECT a.id,a.action,a.detail,a."createdAt",a."actorId",
            COALESCE(u.name,a."actorId") AS "actorName"
            FROM "TraineeAccessAudit" a LEFT JOIN "User" u ON u.id=a."actorId"
            WHERE a."userId"=%s AND (%s::bigint IS NULL OR a.id<%s)
            ORDER BY a.id DESC LIMIT 31''', (userId, before, before)).fetchall()
    return {'items': rows[:30], 'nextCursor': rows[29]['id'] if len(rows) > 30 else None}
