"""Exercise writes against session-local TEMP tables, then roll everything back.

No application records, sign-in accounts or persistent sequences are modified.
"""
from contextlib import contextmanager
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from psycopg import sql
from app.main import app
from app.auth import authenticate, Principal
from app.database import lms_connection, close_pools
from app import trainer_admin, portals, program_actions, program_content, modules


try:
    with lms_connection() as db, db.transaction(force_rollback=True):
        for table in ('User', 'TrainingProgram', 'TrainingBatch', 'TrainerProfile',
                      'TrainerProgramAssignment', 'TrainerBatchAssignment', 'Enrollment',
                      'Module', 'Topic', 'Attachment', 'TopicProgress', 'TrainingTask'):
            db.execute(sql.SQL('CREATE TEMP TABLE {} (LIKE public.{} INCLUDING DEFAULTS INCLUDING INDEXES) ON COMMIT DROP')
                .format(sql.Identifier(table), sql.Identifier(table)))
        db.execute('CREATE TEMP SEQUENCE trainee_id_sequence')
        db.execute("SET LOCAL search_path TO pg_temp, public")
        db.execute('CREATE TEMP SEQUENCE fixture_module_id START 1000')
        db.execute('CREATE TEMP SEQUENCE fixture_topic_id START 1000')
        db.execute('ALTER TABLE "Module" ALTER COLUMN id SET DEFAULT nextval(\'fixture_module_id\')')
        db.execute('ALTER TABLE "Topic" ALTER COLUMN id SET DEFAULT nextval(\'fixture_topic_id\')')
        db.execute('''INSERT INTO "TrainingProgram" (id,title,description,picture,"updatedAt","modulesOrder",users,"resumeFiles")
            VALUES (11,'Test','','',now(),ARRAY[10,20,30],ARRAY[]::text[],ARRAY[]::text[])''')
        db.execute('''INSERT INTO "TrainingBatch" (id,name,"trainingProgramId","updatedAt")
            VALUES (21,'Assigned',11,now()),(22,'Other',11,now())''')
        db.execute('''INSERT INTO "User" (id,name,email) VALUES
            ('learner-one','One','one@example.test'),('learner-two','Two','two@example.test')''')
        db.execute('''INSERT INTO "Enrollment" (id,"userId","trainingProgramId","trainingBatchId","updatedAt")
            VALUES (31,'learner-one',11,21,now()),(32,'learner-two',11,22,now())''')

        @contextmanager
        def connection():
            yield db

        def directory(path, params):
            return [{'name': 'trainer'}] if path.endswith('/roles') else {'name': 'Trainer', 'email': 'trainer@example.test'}

        def principal(subject, permissions):
            app.dependency_overrides[authenticate] = lambda: Principal(subject=subject, permissions=frozenset(permissions))

        with patch.object(trainer_admin, 'lms_connection', connection), \
             patch.object(portals, 'lms_connection', connection), \
             patch.object(program_actions, 'lms_connection', connection), \
             patch.object(program_content, 'lms_connection', connection), \
             patch.object(modules, 'lms_connection', connection), \
             patch.object(modules, 'remove_stored_files') as cleanup, \
             patch.object(trainer_admin, 'management_get', directory), TestClient(app) as client:
            principal('admin', ['admin:dashboards'])
            body = {'userId': 'trainer-one', 'trainingBatchIds': [21]}
            response = client.put('/api/lms/admin/trainers', json=body)
            assert response.status_code == 200, response.status_code
            principal('trainer-one', ['read:assigned-training', 'read:assigned-progress'])
            data = client.get('/api/lms/trainer/overview').json()
            assert [t['userId'] for t in data['programs'][0]['trainees']] == ['learner-one']
            print('Batch assignment isolates trainees in other batches: passed')
            principal('admin', ['admin:dashboards'])
            body.update(trainingBatchIds=[], trainingProgramIds=[11])
            assert client.put('/api/lms/admin/trainers', json=body).status_code == 200
            principal('trainer-one', ['read:assigned-training', 'read:assigned-progress'])
            data = client.get('/api/lms/trainer/overview').json()
            assert {t['userId'] for t in data['programs'][0]['trainees']} == {'learner-one', 'learner-two'}
            print('Program assignment includes both batches: passed')
            learner = Principal(subject='learner-one', permissions=frozenset(['read:my-training']))
            assert program_content.can_read_program(db, learner, 11)
            db.execute('UPDATE "TrainingProgram" SET users=ARRAY[\'learner-one\'] WHERE id=11')
            db.execute('UPDATE "Enrollment" SET status=\'CANCELLED\' WHERE "userId"=\'learner-one\'')
            assert not program_content.can_read_program(db, learner, 11)
            db.execute('UPDATE "Enrollment" SET status=\'ACTIVE\',"expiresAt"=now()-interval \'1 day\' WHERE "userId"=\'learner-one\'')
            assert not program_content.can_read_program(db, learner, 11)
            print('Cancelled and expired enrollments override legacy membership: passed')
            principal('admin', ['admin:dashboards'])
            assert client.post('/api/lms/training-programs/module-order', json={
                'trainingProgramId': 11, 'source': 0, 'destination': 2}).status_code == 200
            assert db.execute('SELECT "modulesOrder" FROM "TrainingProgram" WHERE id=11').fetchone()['modulesOrder'] == [30,20,10]
            assert client.patch('/api/lms/training-programs/11/archive').status_code == 204
            principal('trainer-one', ['read:assigned-training', 'read:assigned-progress'])
            assert client.get('/api/lms/trainer/overview').json()['programs'] == []
            print('Module reordering and archived-content exclusion: passed')
            principal('admin', ['admin:dashboards'])
            created = client.post('/api/lms/modules', json={'title': 'Module', 'trainingProgramId': 11})
            assert created.status_code == 201
            module_id = created.json()['id']
            path = f'/api/lms/modules/{module_id}'
            payload = {'title': 'Edited', 'trainingProgramId': 11,
                'topics': [{'title': 'Lesson', 'videoLink': 'https://example.test/video'}]}
            assert client.put(path, json=payload).status_code == 200
            topic_id = db.execute('SELECT id FROM "Topic" WHERE "modulesId"=%s', (module_id,)).fetchone()['id']
            invalid = {**payload, 'topics': [{'id': 99999, 'title': 'Other module topic', 'videoLink': None}]}
            assert client.put(path, json=invalid).status_code == 400
            assert db.execute('SELECT id FROM "Topic" WHERE id=%s', (topic_id,)).fetchone()
            db.execute('INSERT INTO "Attachment" (id,title,file,"topicId") VALUES (2000,\'File\',\'https://example.test/file\',%s)', (topic_id,))
            content = client.get('/api/lms/training-programs/11/admin-content')
            assert content.status_code == 200
            lesson = content.json()['modules'][0]['topics'][0]
            assert lesson['id'] == topic_id and lesson['attachments'][0]['id'] == 2000
            assert client.patch('/api/lms/training-programs/11/archive').status_code == 204
            player = client.get('/api/lms/training-programs/11/content')
            assert player.status_code == 200 and player.json()['trainingTasks'] == []
            assert player.json()['modules'][0]['topics'][0]['id'] == topic_id
            print('Course content includes nested lessons and attachments: passed')
            assert client.delete(path).status_code == 200
            assert db.execute('SELECT id FROM "Topic" WHERE id=%s', (topic_id,)).fetchone() is None
            assert db.execute('SELECT id FROM "Attachment" WHERE id=2000').fetchone() is None
            assert module_id not in db.execute('SELECT "modulesOrder" FROM "TrainingProgram" WHERE id=11').fetchone()['modulesOrder']
            cleanup.assert_called_with(['https://example.test/file'])
            print('Module create/edit/delete and foreign-topic rejection: passed')
            principal('learner-one', ['read:my-training'])
            identity = {'name': 'One', 'email': 'one@example.test'}
            assert client.post('/api/lms/trainee/identity', json=identity).status_code == 204
            assert client.post('/api/lms/trainee/identity', json=identity).status_code == 204
            row = db.execute('SELECT "traineeId" FROM "User" WHERE id=%s', ('learner-one',)).fetchone()
            assert row['traineeId'] == 'FSI1'
            assert client.post('/api/lms/trainee/identity', json={**identity, 'userId': 'learner-two'}).status_code == 422
            assert db.execute('SELECT "traineeId" FROM "User" WHERE id=%s', ('learner-two',)).fetchone()['traineeId'] is None
            print('Identity synchronization is idempotent and subject-scoped: passed')
        print('All checks used temporary tables; transaction will be rolled back.')
finally:
    app.dependency_overrides.clear()
    close_pools()
