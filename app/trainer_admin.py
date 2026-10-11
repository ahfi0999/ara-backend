from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from .auth import require_permission
from .database import lms_connection
from .identity_admin import management_get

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


@router.get('/trainer-setup')
def trainer_setup():
    roles = management_get('roles', {'name_filter': 'trainer'})
    role = next((r for r in roles if r['name'] == 'trainer'), None)
    trainers = []
    if role:
        for page in range(1000):
            users = management_get(f"roles/{role['id']}/users", {'page': page, 'per_page': 100})
            trainers.extend({'value': u['user_id'], 'label': u.get('name') or u.get('email') or u['user_id']}
                for u in users if u.get('user_id'))
            if len(users) < 100:
                break
        else:
            raise HTTPException(503, 'Identity directory pagination limit exceeded')
    with lms_connection() as db:
        rows = profiles(db)
        programs = db.execute('SELECT id::text AS value,title AS label FROM "TrainingProgram" WHERE NOT archived').fetchall()
        batches = db.execute('''SELECT b.id::text AS value,b.name || ' — ' || p.title AS label
            FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId" WHERE NOT p.archived''').fetchall()
    return {'trainers': trainers, 'profiles': rows, 'programs': programs, 'batches': batches}


class TrainerProfileInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    userId: str = Field(min_length=1)
    bio: str = Field(default='', max_length=2000)
    expertise: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]] = Field(default_factory=list, max_length=30)
    active: bool = Field(default=True, strict=True)
    trainingProgramIds: list[Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=list, max_length=200)
    trainingBatchIds: list[Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=list, max_length=200)


@router.put('/trainers')
def save_trainer(body: TrainerProfileInput):
    path = 'users/' + quote(body.userId, safe='')
    user = management_get(path, {})
    roles = management_get(path + '/roles', {'per_page': 100})
    if not any(r['name'] == 'trainer' for r in roles):
        raise HTTPException(400, 'Assign the Trainer role before configuring this profile.')
    program_ids, batch_ids = list(dict.fromkeys(body.trainingProgramIds)), list(dict.fromkeys(body.trainingBatchIds))
    with lms_connection() as db:
        programs = db.execute('SELECT id FROM "TrainingProgram" WHERE id=ANY(%s) AND NOT archived FOR SHARE', (program_ids,)).fetchall()
        batches = db.execute('''SELECT b.id FROM "TrainingBatch" b JOIN "TrainingProgram" p ON p.id=b."trainingProgramId"
            WHERE b.id=ANY(%s) AND NOT p.archived FOR SHARE OF b,p''', (batch_ids,)).fetchall()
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
    return {'message': 'Trainer profile and assignments saved'}
