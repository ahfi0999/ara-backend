"""Trainers may edit only assigned courses and batches; removals that touch trainee progress stay admin-only."""
from contextlib import contextmanager
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import modules, program_actions, trainer_workspace

TRAINER = Principal(subject='trainer-1', permissions=frozenset(['read:assigned-training', 'read:assigned-progress']))
TRAINEE = Principal(subject='trainee-1', permissions=frozenset(['read:my-training']))


class Database:
    """Answers the few queries these endpoints make; `assigned` controls the trainer scope check."""
    def __init__(self, assigned, topics=(1, 2), tables=()):
        self.assigned, self.topics, self.tables, self.calls, self._row = assigned, list(topics), set(tables), [], None
    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if 'TrainerProfile' in sql:
            self._row = {'?column?': 1} if self.assigned else None
        elif 'to_regclass' in sql:
            self._row = {'name': params[0] if params and params[0].strip('"') in self.tables else None}
        elif 'FROM "Module" WHERE id' in sql:
            self._row = {'trainingProgramId': 7, 'id': 3}
        elif 'SELECT id FROM "Topic"' in sql:
            self._rows = [{'id': i} for i in self.topics]
        elif 'FROM "TrainingProgram" WHERE id' in sql:
            self._row = {'id': 7, 'modulesOrder': [3, 4]}
        elif sql.lstrip().startswith('INSERT INTO "Module"'):
            self._row = {'id': 9, 'title': 'New', 'trainingProgramId': 7}
        else:
            self._row = None
        return self
    def fetchone(self):
        return self._row
    def fetchall(self):
        return getattr(self, '_rows', [])


@pytest.fixture
def client(monkeypatch):
    state = {}
    def use(principal, db):
        @contextmanager
        def connection():
            yield db
        for module in (modules, program_actions, trainer_workspace):
            monkeypatch.setattr(module, 'lms_connection', connection)
        app.dependency_overrides[authenticate] = lambda: principal
        state['db'] = db
        return db
    with TestClient(app) as test_client:
        yield test_client, use
    app.dependency_overrides.clear()


def writes(db):
    return [sql for sql, _ in db.calls if sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]


def test_trainee_cannot_edit_or_use_trainer_workspace(client):
    http, use = client
    db = use(TRAINEE, Database(assigned=True))
    assert http.post('/api/lms/modules', json={'title': 'x', 'trainingProgramId': 7}).status_code == 403
    assert http.get('/api/lms/trainer/batches').status_code == 403
    assert http.post('/api/lms/trainer/batches/1/announcements', json={'title': 'a', 'body': 'b'}).status_code == 403
    assert db.calls == []


def test_unassigned_trainer_cannot_add_module(client):
    http, use = client
    db = use(TRAINER, Database(assigned=False))
    response = http.post('/api/lms/modules', json={'title': 'Week 1', 'trainingProgramId': 7})
    assert response.status_code == 403
    assert writes(db) == []


def test_assigned_trainer_adds_module_and_it_is_logged(client):
    http, use = client
    db = use(TRAINER, Database(assigned=True))
    assert http.post('/api/lms/modules', json={'title': 'Week 1', 'trainingProgramId': 7}).status_code == 201
    logged = [params for sql, params in db.calls if 'TraineeAccessAudit' in sql]
    assert len(logged) == 1 and logged[0][0] == 'trainer-1' and logged[0][2] == 'Course module added'


def test_trainer_can_edit_lessons_but_not_remove_them(client):
    http, use = client
    body = {'title': 'Week 1', 'trainingProgramId': 7,
            'topics': [{'id': 1, 'title': 'Intro', 'videoLink': 'https://vimeo.com/1'}]}
    db = use(TRAINER, Database(assigned=True, topics=(1, 2)))
    assert http.put('/api/lms/modules/3', json=body).status_code == 403
    assert not any('DELETE' in sql for sql in writes(db))
    body['topics'].append({'id': 2, 'title': 'Next', 'videoLink': ''})
    body['topics'].append({'title': 'New lesson', 'videoLink': 'https://vimeo.com/2'})
    db = use(TRAINER, Database(assigned=True, topics=(1, 2)))
    assert http.put('/api/lms/modules/3', json=body).status_code == 200
    assert any(sql.lstrip().startswith('INSERT INTO "Topic"') for sql in writes(db))


def test_trainer_cannot_delete_a_module(client):
    http, use = client
    db = use(TRAINER, Database(assigned=True))
    assert http.delete('/api/lms/modules/3').status_code == 403
    assert db.calls == []


def test_assigned_trainer_can_reorder_modules(client):
    http, use = client
    use(TRAINER, Database(assigned=True))
    assert http.post('/api/lms/training-programs/module-order',
                     json={'trainingProgramId': 7, 'source': 0, 'destination': 1}).status_code == 200
    use(TRAINER, Database(assigned=False))
    assert http.post('/api/lms/training-programs/module-order',
                     json={'trainingProgramId': 7, 'source': 0, 'destination': 1}).status_code == 403


def test_announcements_need_the_table_and_the_batch(client):
    http, use = client
    db = use(TRAINER, Database(assigned=True))
    assert http.post('/api/lms/trainer/batches/1/announcements', json={'title': 'Hi', 'body': 'Class at 6'}).status_code == 409
    assert writes(db) == []
    db = use(TRAINER, Database(assigned=False, tables={'BatchAnnouncement'}))
    assert http.post('/api/lms/trainer/batches/1/announcements', json={'title': 'Hi', 'body': 'Class at 6'}).status_code == 403
    assert writes(db) == []
    assert http.get('/api/lms/trainer/batches/1/announcements').status_code == 403


def test_learner_announcements_report_when_unavailable(client):
    http, use = client
    use(TRAINEE, Database(assigned=False))
    assert http.get('/api/lms/trainee/announcements').json() == {'available': False, 'items': []}


def test_orm_variant_uses_named_parameters():
    from app.trainer_scope import _orm, _COURSE
    converted = _orm(_COURSE)
    assert '%s' not in converted and ':p0' in converted and ':p2' in converted
