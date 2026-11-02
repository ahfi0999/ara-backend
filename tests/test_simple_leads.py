from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.auth import Principal, authenticate
from app.main import app
from app import lead_conversion as conversion
from app.simple_leads import LeadBody, ConvertBody, source_group


@pytest.mark.parametrize('source,group', [('email','Email'),('gmail','Email'),('call','Phone'),
    ('interakt','WhatsApp'),('fb','Facebook'),('referral','Other'),(None,'Other')])
def test_source_metrics_classification(source, group):
    assert source_group(source) == group


def test_input_requires_contact_valid_email_and_explicit_enrollment():
    for values in [dict(name='A'),dict(name='A',email='invalid'),dict(name='A',phone='garbage'),
                   dict(name='A',email='a@example.com',status='enrolled')]:
        with pytest.raises(ValueError): LeadBody(**values)
    for values in [dict(trainingProgramId=1,trainingBatchId=2,confirmed=False),
                   dict(trainingProgramId=1,trainingBatchId=None,confirmed=True)]:
        with pytest.raises(ValueError): ConvertBody(**values)


def test_full_lead_workspace_is_blocked_but_fees_crm_is_available_to_admin():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin', permissions=frozenset({'admin:dashboards'}))
    try:
        with TestClient(app) as client:
            for path in ['/api/lead-management/cases',
                         '/api/lead-management/agents','/api/lead-management/cron/campaigns']:
                for method in ('GET','POST','DELETE'):
                    assert client.request(method,path).status_code == 403
            assert client.post('/api/lead-management/leads', json={}).status_code == 403
            assert client.patch('/api/lead-management/leads/11111111-1111-4111-8111-111111111111', json={}).status_code == 403
            assert client.get('/api/me').status_code == 200
            assert client.get('/health/live').status_code == 200
            assert client.post('/api/lms/crm', data={}).status_code == 422
            assert client.post('/api/lms/crm/1/onboard', json={}).status_code == 422
    finally: app.dependency_overrides.clear()


def test_new_lead_api_requires_admin():
    with TestClient(app) as client:
        assert client.get('/api/lms/leads').status_code == 401
        app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee',permissions=frozenset())
        try: assert client.get('/api/lms/leads').status_code == 403
        finally: app.dependency_overrides.clear()


def test_fees_crm_still_requires_admin():
    with TestClient(app) as client:
        assert client.get('/api/lms/crm/overview').status_code == 401
        app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee',permissions=frozenset())
        try:
            assert client.get('/api/lms/crm/overview').status_code == 403
        finally:
            app.dependency_overrides.clear()


@pytest.fixture
def setup_conversion(monkeypatch):
    db = Mock()
    receipt = {'trainingProgramId': 1, 'trainingBatchId': 2, 'enrollmentId': 4, 'userId': 'trainee'}
    batch = {'trainingProgramId': 1, 'status': 'RUNNING', 'capacity': 20}
    result = Mock()
    result.mappings.return_value.first.side_effect = [None, batch]
    result.mappings.return_value.one.return_value = receipt
    db.execute.return_value = result
    program = SimpleNamespace(archived=False,users=[])
    db.scalar.side_effect = [program, 0, None]
    @contextmanager
    def uow(): yield db
    monkeypatch.setattr(conversion,'unit_of_work',uow)
    monkeypatch.setattr(conversion,'roles_list',lambda:[{'id':'r','name':'trainee'}])
    monkeypatch.setattr(conversion,'management_get',lambda *args:[{'user_id':'trainee','name':'A'}])
    monkeypatch.setattr(conversion,'management_list',lambda *args:[{'id':'r','name':'trainee'}])
    write = Mock()
    monkeypatch.setattr(conversion,'management_write',write)
    monkeypatch.setattr(conversion,'sync_role',Mock())
    monkeypatch.setattr(conversion,'link_enrollment',Mock())
    return db,result,program,write,receipt


def call_conversion(**overrides):
    args=dict(lead={'id':'lead','name':'A','email':'a@example.com','source':'Email'},tenant='tenant',
              program_id=1,batch_id=2,principal=Principal(subject='admin',permissions=frozenset()))
    return conversion.enroll_lead(**{**args,**overrides})


def test_repeat_conversion_uses_receipt_without_identity_or_enrollment_changes(setup_conversion):
    db,result,program,write,receipt=setup_conversion
    result.mappings.return_value.first.side_effect=[receipt]
    assert call_conversion()['enrollmentId']==4
    db.add.assert_not_called()
    db.scalar.assert_not_called()
    write.assert_not_called()


def test_repeat_conversion_cannot_change_course(setup_conversion):
    db,result,program,write,receipt=setup_conversion
    result.mappings.return_value.first.side_effect=[receipt]
    with pytest.raises(HTTPException) as exc: call_conversion(program_id=99)
    assert exc.value.status_code==409
    db.add.assert_not_called()


def test_new_enrollment_preserves_membership_and_saves_receipt(setup_conversion):
    db,result,program,write,receipt=setup_conversion
    assert call_conversion()['enrollmentId']==4
    db.add.assert_called_once()
    assert program.users==['trainee']
    assert 'INSERT INTO "LeadConversion"' in str(db.execute.call_args.args[0])
    assert db.execute.call_args.args[1]['actor']=='admin'


def test_existing_enrollment_is_linked_without_duplicate(setup_conversion):
    db,result,program,write,receipt=setup_conversion
    db.scalar.side_effect=[program,0,SimpleNamespace(id=4,status='ACTIVE',expiresAt=None,trainingBatchId=2)]
    call_conversion()
    db.add.assert_not_called()


@pytest.mark.parametrize('batch', [{'trainingProgramId':99,'status':'RUNNING','capacity':20},
                                 {'trainingProgramId':1,'status':'COMPLETED','capacity':20}])
def test_invalid_batch_rejected_before_identity_write(setup_conversion,batch):
    db,result,program,write,receipt=setup_conversion
    result.mappings.return_value.first.side_effect=[None,batch]
    with pytest.raises(HTTPException): call_conversion()
    write.assert_not_called()
    db.add.assert_not_called()


def test_staff_email_never_converted(setup_conversion,monkeypatch):
    db,result,program,write,receipt=setup_conversion
    monkeypatch.setattr(conversion,'management_list',lambda *args:[{'id':'staff','name':'admin'}])
    with pytest.raises(HTTPException) as exc: call_conversion()
    assert exc.value.status_code==409
    write.assert_not_called()
    db.add.assert_not_called()


def test_full_batch_does_not_create_identity_or_enrollment(setup_conversion):
    db,result,program,write,receipt=setup_conversion
    db.scalar.side_effect=[program,20]
    with pytest.raises(HTTPException) as exc: call_conversion()
    assert exc.value.status_code==409
    write.assert_not_called()
    db.add.assert_not_called()


def test_blocked_identity_cannot_be_enrolled(setup_conversion,monkeypatch):
    db,result,program,write,receipt=setup_conversion
    monkeypatch.setattr(conversion,'management_get',lambda *args:[{'user_id':'trainee','blocked':True}])
    with pytest.raises(HTTPException) as exc: call_conversion()
    assert exc.value.status_code==409
    write.assert_not_called()
    db.add.assert_not_called()
