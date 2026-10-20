from app.trainer_admin import contact_details, training_details
from contextlib import contextmanager
from types import SimpleNamespace
from app import trainer_admin


def test_contact_details_only_exposes_known_fields():
    assert contact_details({
        'phone_number': ' +91 1234567890 ',
        'user_metadata': {'address': {'street': '12 Test Street', 'city': 'Chennai',
            'state': None, 'country': 'India'}, 'privateNote': 'never expose'},
    }) == {'address': '12 Test Street, Chennai, India', 'phone': '+91 1234567890'}


def test_missing_or_malformed_contacts_are_not_fabricated():
    assert contact_details({}) == {'address': '', 'phone': ''}
    assert contact_details({'user_metadata': ['unexpected']}) == {'address': '', 'phone': ''}
    assert contact_details({'user_metadata': {'address': ['unexpected'], 'phone': 123}}) == {
        'address': '', 'phone': ''}
    assert contact_details({'user_metadata': {'address': ' Test address ', 'phoneNumber': ' 123 '}}) == {
        'address': 'Test address', 'phone': '123'}


def test_training_history_includes_course_and_direct_batch_assignments_without_duplicates():
    programs = [
        {'value': '1', 'label': 'Web'},
        {'value': '2', 'label': 'Archived course', 'archived': True},
        {'value': '3', 'label': 'Unassigned'},
    ]
    batches = [
        {'value': '10', 'label': 'Running', 'trainingProgramId': 1, 'status': 'RUNNING'},
        {'value': '11', 'label': 'Completed', 'trainingProgramId': 1, 'status': 'COMPLETED'},
        {'value': '12', 'label': 'Upcoming', 'trainingProgramId': 1, 'status': 'UPCOMING'},
        {'value': '20', 'label': 'Historical', 'trainingProgramId': 2, 'status': 'COMPLETED'},
        {'value': '30', 'label': 'Other trainer', 'trainingProgramId': 3, 'status': 'RUNNING'},
    ]
    result = training_details({
        'programAssignments': [{'trainingProgramId': 1}],
        'batchAssignments': [{'trainingBatchId': 10}, {'trainingBatchId': 20}],
    }, programs, batches)
    assert result == {
        'assignedCourses': [{'value': '1', 'label': 'Web'}, {'value': '2', 'label': 'Archived course'}],
        'runningBatches': [{'value': '10', 'label': 'Running'}],
        'completedBatches': [{'value': '11', 'label': 'Completed'}, {'value': '20', 'label': 'Historical'}],
    }
    assert training_details({}, programs, batches) == {
        'assignedCourses': [], 'runningBatches': [], 'completedBatches': []}


def test_setup_combines_contacts_and_status_but_keeps_archived_courses_out_of_editor(monkeypatch):
    users = [
        {'id': 't1', 'name': 'Trainer', 'email': 'trainer@example.test', 'blocked': True,
            'roles': [{'roleName': 'trainer'}]},
        {'id': 't2', 'name': 'New trainer', 'email': '', 'blocked': False,
            'roles': [{'roleName': 'trainer'}]},
        {'id': 's1', 'name': 'Student', 'email': '', 'blocked': False,
            'roles': [{'roleName': 'trainee'}]},
    ]
    monkeypatch.setattr(trainer_admin, 'directory', lambda: (users, []))
    monkeypatch.setattr(trainer_admin, 'identity_snapshot', lambda: ([
        {'user_id': 't1', 'phone_number': '123', 'user_metadata': {'address': 'Test street', 'secret': 'excluded'}},
    ], [], []))
    monkeypatch.setattr(trainer_admin, 'profiles', lambda db: [{
        'userId': 't1', 'active': True,
        'programAssignments': [{'trainingProgramId': 1}], 'batchAssignments': [],
    }])
    class Database:
        def execute(self, sql):
            if 'FROM "TrainingProgram"' in sql:
                rows = [{'value': '1', 'label': 'Archived', 'archived': True}]
            else:
                rows = [{'value': '10', 'label': 'Past cohort', 'archived': True,
                    'trainingProgramId': 1, 'status': 'COMPLETED'}]
            return SimpleNamespace(fetchall=lambda: rows)
    @contextmanager
    def connection():
        yield Database()
    monkeypatch.setattr(trainer_admin, 'lms_connection', connection)
    result = trainer_admin.trainer_setup()
    first, second = result['trainers']
    assert first['status'] == 'Blocked'
    assert first['email'] == 'trainer@example.test'
    assert first['phone'] == '123'
    assert first['address'] == 'Test street'
    assert first['completedBatches'] == [{'value': '10', 'label': 'Past cohort'}]
    assert 'secret' not in str(result)
    assert second['status'] == 'Inactive'
    assert result['programs'] == result['batches'] == []
