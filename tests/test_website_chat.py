from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app.lead_management import website_chat,intake


def test_public_keys_fail_closed_without_database():
    client=TestClient(app)
    with patch.object(website_chat,'get_settings',return_value=Settings(_env_file=None,intake_api_key='fixture')),patch.object(intake,'capture') as capture,patch.object(website_chat,'poll_data') as poll:
        # A missing or wrong key is refused outright; website chat is closed while the CRM is Leads only.
        assert client.post('/api/lead-management/leads/intake',json={'name':'Visitor'}).status_code==401
        assert client.post('/api/lead-management/leads/intake',headers={'x-intake-key':'wrong'},json={'name':'Visitor'}).status_code==401
        assert client.post('/api/lead-management/website-chat/poll').status_code==403
        assert client.post('/api/lead-management/website-chat/send',headers={'x-intake-key':'wrong'}).status_code==403
        capture.assert_not_called();poll.assert_not_called()


def test_website_validation_and_honeypot():
    website_chat._hits.clear();client=TestClient(app);headers={'x-intake-key':'fixture'}
    with patch.object(website_chat,'get_settings',return_value=Settings(_env_file=None,intake_api_key='fixture')),patch.object(intake,'capture') as capture:
        assert client.post('/api/lead-management/leads/intake',headers=headers,json={'company':'bot'}).json()=={'ok':True}
        assert client.post('/api/lead-management/leads/intake',headers=headers,json={'name':'Visitor'}).status_code==400
        assert client.post('/api/lead-management/website-chat/send',headers=headers,json={'body':'Hi'}).status_code==403
        capture.assert_not_called()


def test_rate_window_and_source_urls():
    website_chat._hits.clear()
    with patch.object(website_chat,'monotonic',return_value=100):
        assert website_chat.allow('fixture',1)
        assert not website_chat.allow('fixture',1)
    with patch.object(website_chat,'monotonic',return_value=161):assert website_chat.allow('fixture',1)
    for value in ('javascript:alert(1)','https://user:password@example.test','https://[broken',None):assert intake.source_url(value) is None
    assert intake.source_url('https://example.test/contact')=='https://example.test/contact'
