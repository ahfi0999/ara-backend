from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from .auth import Principal, require_permission
from .database import lms_connection
from .identity_admin import management_get, management_patch
from .admin_activity import record_activity
from .user_directory import account_status, directory, filter_users, identity_snapshot

router = APIRouter(prefix='/api/lms/admin', tags=['Trainer administration'],
    dependencies=[Depends(require_permission('admin:dashboards'))])


def profiles(db):
    rows = db.execute('SELECT * FROM "TrainerProfile" ORDER BY "createdAt" DESC').fetchall()
    programs = db.execute('SELECT "trainerId","trainingProgramId" FROM "TrainerProgramAssignment"').fetchall()
    batches = db.execute('SELECT "trainerId","trainingBatchId" FROM "TrainerBatchAssignment"').fetchall()
    for row in rows:
        row['programAssignments'] = [{'trainingProgramId': p['trainingProgramId']} for p in programs if p['trainerId'] == row['userId']]
        row['batchAssignments'] = [{'trainingBatchId': b['trainingBatchId']} for b in batches if b['trainerId'] == row['userId']]
    return rows


@router.get('/trainers')
def trainer_profiles():
    with lms_connection() as db:
        rows = profiles(db)
        users = db.execute('SELECT id,name,email FROM "User" WHERE id=ANY(%s)', ([r['userId'] for r in rows],)).fetchall()
    by_id = {u['id']: {'name': u['name'], 'email': u['email']} for u in users}
    for row in rows:
        row['user'] = by_id.get(row['userId'])
    return rows


def contact_details(identity):
    """Expose only contact fields, never the complete identity metadata."""
    metadata = identity.get('user_metadata')
    metadata = metadata if isinstance(metadata, dict) else {}
    address = metadata.get('address')
    if isinstance(address, dict):
        address = ', '.join(value.strip() for key in
            ('street', 'city', 'state', 'postalCode', 'country')
            if isinstance(value := address.get(key), str) and value.strip())
    phone = metadata.get('phoneNumber') if 'phoneNumber' in metadata else identity.get('phone_number') or metadata.get('phone')
    return {
        'address': address.strip() if isinstance(address, str) else '',
        'phone': phone.strip() if isinstance(phone, str) else '',
    }


def training_details(profile, programs, batches):
    course_ids = {p['trainingProgramId'] for p in profile.get('programAssignments', [])}
    batch_ids = {b['trainingBatchId'] for b in profile.get('batchAssignments', [])}
    assigned_batches = [b for b in batches if int(b['value']) in batch_ids
        or b['trainingProgramId'] in course_ids]
    assigned_course_ids = course_ids | {b['trainingProgramId'] for b in assigned_batches}
    return {
        'assignedCourses': [{'value': p['value'], 'label': p['label']} for p in programs
            if int(p['value']) in assigned_course_ids],
        'runningBatches': [{'value': b['value'], 'label': b['label']} for b in assigned_batches if b['status'] == 'RUNNING'],
        'completedBatches': [{'value': b['value'], 'label': b['label']} for b in assigned_batches if b['status'] == 'COMPLETED'],
    }


@router.get('/trainer-setup')
def trainer_setup():
    users, _ = directory()
    identities, _, _ = identity_snapshot()
    identity_by_id = {u['user_id']: u for u in identities}
    trainers = [{'value': u['id'], 'label': u['name'], 'email': u['email'],
        **contact_details(identity_by_id.get(u['id'], {}))} for u in filter_users(users, role='trainer')]
    blocked = {u['id'] for u in users if u['blocked']}
    with lms_connection() as db:
        rows = profiles(db)
        by_id = {p['userId']: p for p in rows}
        for trainer in trainers:
            trainer['status'] = account_status(trainer['value'] in blocked, ['trainer'],
                trainer_active=by_id.get(trainer['value'], {}).get('active', False))
        programs = db.execute('SELECT id::text AS value,title AS label,archived FROM "TrainingProgram" ORDER BY title,id').fetchall()
        batches = db.execute('''SELECT b.id::text AS value,b.name || ' - ' || p.title AS label,
            b."trainingProgramId",b.status,p.archived
            FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
            ORDER BY b.name,b.id''').fetchall()
        for trainer in trainers:
            trainer.update(training_details(by_id.get(trainer['value'], {}), programs, batches))
    return {'trainers': trainers, 'profiles': rows,
        'programs': [{'value': p['value'], 'label': p['label']} for p in programs if not p['archived']],
        'batches': [{'value': b['value'], 'label': b['label']} for b in batches if not b['archived']]}


class TrainerProfileInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1)
    bio: str = Field(default='', max_length=2000)
    expertise: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]] = Field(default_factory=list, max_length=30)
    active: bool = Field(default=True, strict=True)
    trainingProgramIds: list[Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=list, max_length=200)
    trainingBatchIds: list[Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=list, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=1000)


@router.put('/trainers')
def save_trainer(body: TrainerProfileInput, principal: Annotated[Principal, Depends(require_permission('admin:dashboards'))]):
    path = 'users/' + quote(body.userId, safe='')
    user = management_get(path, {})
    roles = management_get(path + '/roles', {'per_page': 100})
    if not any(r['name'] == 'trainer' for r in roles):
        raise HTTPException(400, 'Assign the Trainer role before configuring this profile.')
    program_ids, batch_ids = list(dict.fromkeys(body.trainingProgramIds)), list(dict.fromkeys(body.trainingBatchIds))
    with lms_connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,8100))', (body.userId,))
        before = db.execute('SELECT active FROM "TrainerProfile" WHERE "userId"=%s', (body.userId,)).fetchone()
        programs = db.execute('''SELECT p.id FROM "TrainingProgram" p WHERE p.id=ANY(%s)
            AND (NOT p.archived OR EXISTS (SELECT 1 FROM "TrainerProgramAssignment" a
                WHERE a."trainingProgramId"=p.id AND a."trainerId"=%s)) FOR SHARE OF p''',
            (program_ids, body.userId)).fetchall()
        batches = db.execute('''SELECT b.id FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
            WHERE b.id=ANY(%s) AND (NOT p.archived OR EXISTS (SELECT 1 FROM "TrainerBatchAssignment" a
                WHERE a."trainingBatchId"=b.id AND a."trainerId"=%s)) FOR SHARE OF b,p''',
            (batch_ids, body.userId)).fetchall()
        if len(programs) != len(program_ids) or len(batches) != len(batch_ids):
            raise HTTPException(400, 'A selected training program or batch is unavailable.')
        db.execute('''INSERT INTO "User" (id,name,email) VALUES (%s,%s,%s)
            ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name,email=EXCLUDED.email''',
            (body.userId, user.get('name') or user.get('email') or 'Trainer', user.get('email') or ''))
        db.execute('''INSERT INTO "TrainerProfile" ("userId",bio,expertise,active,"updatedAt") VALUES (%s,%s,%s,%s,now())
            ON CONFLICT ("userId") DO UPDATE SET bio=EXCLUDED.bio,expertise=EXCLUDED.expertise,
            active=EXCLUDED.active,"updatedAt"=now()''', (body.userId, body.bio, body.expertise, body.active))
        db.execute('DELETE FROM "TrainerProgramAssignment" WHERE "trainerId"=%s', (body.userId,))
        db.execute('DELETE FROM "TrainerBatchAssignment" WHERE "trainerId"=%s', (body.userId,))
        for program_id in program_ids:
            db.execute('INSERT INTO "TrainerProgramAssignment" ("trainerId","trainingProgramId") VALUES (%s,%s)', (body.userId, program_id))
        for batch_id in batch_ids:
            db.execute('INSERT INTO "TrainerBatchAssignment" ("trainerId","trainingBatchId") VALUES (%s,%s)', (body.userId, batch_id))
        record_activity(db, principal, body.userId, 'Trainer profile and assignments updated',
            {'trainingProgramIds': program_ids, 'trainingBatchIds': batch_ids,
             'previousActive': before['active'] if before else None, 'active': body.active,
             'contactFields': [field for field in ('phone', 'address') if getattr(body, field) is not None]})
        contact = {}
        if body.phone is not None:
            contact['phoneNumber'] = body.phone.strip()
        if body.address is not None:
            contact['address'] = body.address.strip()
        if contact:
            # Auth0 merges these metadata keys; do not replace unrelated metadata.
            management_patch(path, {'user_metadata': contact})
    return {'message': 'Trainer profile and assignments saved'}
