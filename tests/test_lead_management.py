from types import SimpleNamespace
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.auth import authenticate, Principal
from app.main import app
from app.lead_management.identity import LeadIdentity,resolve_identity
from app.lead_management import database


@pytest.mark.parametrize('path',['identity','users','advisors','catalog','courses','programs','cohorts','views?scope=pipeline_list','summary','groups','leaves','activity','message-templates','leads','pipeline'])
def test_nonadmin_cannot_enter_crm(path):
    app.dependency_overrides[authenticate]=lambda:Principal(subject='learner',permissions=frozenset(['read:my-training']))
    try:
        with patch.object(database,'engine') as engine,TestClient(app) as client:
            assert client.get('/api/lead-management/'+path).status_code==403
            engine.assert_not_called()
    finally:app.dependency_overrides.clear()


def test_invalid_tenant_is_not_used_in_a_query():
    with patch.object(database,'get_settings',return_value=SimpleNamespace(lead_management_tenant_id="';select 1")),patch.object(database,'engine') as engine:
        with pytest.raises(HTTPException) as error:database.default_tenant()
        assert error.value.status_code==503
        engine.assert_not_called()


def test_input_validation_cannot_accept_tenant_or_identity_override():
    app.dependency_overrides[resolve_identity]=lambda:LeadIdentity(user_id='00000000-0000-0000-0000-000000000001',tenant_id='00000000-0000-0000-0000-000000000002',email='fixture@example.test',name='Fixture',role='admin',active=True)
    try:
        with TestClient(app) as client:
            # These CRM modules are closed (Leads only), so no override can reach them.
            assert client.post('/api/lead-management/advisors',json={'name':'Fixture','email':'fixture@example.test','tenant_id':'other'}).status_code==403
            assert client.post('/api/lead-management/cohorts',json={'name':'Fixture','courseId':'00000000-0000-0000-0000-000000000003','startTime':'25:00'}).status_code==403
            assert client.post('/api/lead-management/programs',json={'name':'Fixture','stackId':'00000000-0000-0000-0000-000000000003','price':'NaN'}).status_code==403
    finally:app.dependency_overrides.clear()
