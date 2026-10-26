import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.auth import Principal, authenticate
from app.simple_leads import PipelineBody

ID = '11111111-1111-4111-8111-111111111111'

@pytest.mark.parametrize('method,path', [
    ('GET','/api/lead-management/leads'),
    ('GET','/api/lead-management/tasks'),
    ('POST','/api/lead-management/tasks'),
    ('PATCH',f'/api/lead-management/tasks/{ID}'),
    ('PATCH',f'/api/lms/leads/{ID}/pipeline'),
])
def test_newly_available_lead_routes_keep_authentication_and_admin_permission(method,path):
    with TestClient(app) as client:
        assert client.request(method,path,json={}).status_code == 401
        app.dependency_overrides[authenticate] = lambda: Principal(subject='trainee',permissions=frozenset())
        try:
            assert client.request(method,path,json={}).status_code == 403
        finally:
            app.dependency_overrides.clear()

@pytest.mark.parametrize('payload', [
    {'heat':'hot','leadStatus':'enrolled'},
    {'heat':'invalid','leadStatus':'new'},
    {'heat':'warm','leadStatus':'contacted','feePaid':'1000'},
])
def test_pipeline_cannot_skip_enrollment_or_edit_fees(payload):
    with pytest.raises(ValueError): PipelineBody(**payload)

def test_pipeline_supported_values():
    for heat in ('cold','warm','hot'):
        assert PipelineBody(heat=heat,leadStatus='interested_in_demo').heat == heat
