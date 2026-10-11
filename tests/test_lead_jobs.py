from unittest.mock import patch
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import app
from app.lead_management import jobs
from app.lead_management.campaign_worker import bindings


def test_scheduler_rejects_unconfigured_and_invalid_credentials_before_database():
    client=TestClient(app)
    with patch.object(jobs,'default_tenant') as tenant,patch.object(jobs,'get_settings',return_value=Settings(_env_file=None)):
        assert client.get('/api/lead-management/cron/dedup').status_code==503
        tenant.assert_not_called()
    with patch.object(jobs,'default_tenant') as tenant,patch.object(jobs,'get_settings',return_value=Settings(_env_file=None,cron_secret='fixture')):
        assert client.post('/api/lead-management/cron/dedup',headers={'Authorization':'Bearer wrong'}).status_code==401
        tenant.assert_not_called()


def test_campaign_bindings_preserve_literals_and_fail_missing_values_closed():
    assert bindings({'1':'{{party.name}}','2':'{{lead.program}}','3':'Literal','4':'{{party.__class__}}'}, {'party':{'name':'Visitor'},'lead':{}})=={'1':'Visitor','2':'','3':'Literal','4':''}
