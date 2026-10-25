from unittest.mock import patch
from fastapi.testclient import TestClient
from fastapi import HTTPException
from app.main import app
from app.config import Settings
from app.lead_management import intake, website_chat, jobs
import pytest
from contextlib import contextmanager
from unittest.mock import Mock


def test_intake_requires_private_key_and_does_not_acknowledge_lost_leads():
    website_chat._hits.clear()
    client=TestClient(app)
    with patch.object(website_chat,'get_settings',return_value=Settings(_env_file=None,intake_api_key='fixture')), patch.object(intake,'capture') as capture:
        payload={'name':'Visitor','email':'visitor@example.test'}
        assert client.post('/api/lead-management/leads/intake',json=payload).status_code==401
        capture.assert_not_called()
        capture.return_value={'ok':True,'number':'LEAD-1'}
        assert client.post('/api/lead-management/leads/intake',json=payload,headers={'x-intake-key':'fixture'}).status_code==200
        capture.side_effect=HTTPException(503,'Unavailable')
        assert client.post('/api/lead-management/leads/intake',json=payload,headers={'x-intake-key':'fixture'}).status_code==503
    website_chat._hits.clear()


def test_gmail_scheduler_is_allowed_but_still_requires_secret():
    with patch.object(jobs,'get_settings',return_value=Settings(_env_file=None,cron_secret='fixture')):
        assert TestClient(app).post('/api/lead-management/cron/gmail').status_code==401


def test_connections_require_admin_and_campaigns_stay_blocked():
    client=TestClient(app)
    assert client.get('/api/lms/leads/integrations').status_code==401
    assert client.get('/api/lead-management/cron/campaigns').status_code==403
    assert client.get('/api/lead-management/inbox').status_code==403


@pytest.mark.parametrize('shared,direction,expected', [(True,'inbound',1),(False,'inbound',0),(True,'outbound',0)])
def test_only_shared_inbound_email_creates_leads(monkeypatch,shared,direction,expected):
    from app.lead_management import gmail_sync
    from app import lead_capture
    db=Mock()
    db.scalar.side_effect=[None,True,'conversation','message','actor']
    @contextmanager
    def current(_): yield db
    monkeypatch.setattr(gmail_sync,'tenant_session',current)
    monkeypatch.setattr(gmail_sync,'get',lambda *args:{'id':'provider1'})
    parsed=dict(counterparty='visitor@example.test',other=None,direction=direction,from_name='Visitor',from_addr='visitor@example.test',
        to=['enquiries@example.test'],cc=[],body='Enquiry',html=None,subject='Enquiry',thread='thread',rfc=None,parent=None,sent='2026-10-21',labels=[],bulk=False,attachments=[])
    monkeypatch.setattr(gmail_sync.gmail_parse,'parse',lambda *args:parsed)
    monkeypatch.setattr(gmail_sync,'known_contact',lambda *args:{'party_id':'party','work_item_id':None})
    ensure=Mock(return_value={'id':'lead','number':'LEAD-1','created':True})
    monkeypatch.setattr(lead_capture,'ensure_lead',ensure)
    assert gmail_sync.ingest('tenant',{'id':'account','email':'enquiries@example.test','refresh_token':'fixture','is_shared':shared},'fixture','provider1',Settings(_env_file=None))
    assert ensure.call_count==expected
