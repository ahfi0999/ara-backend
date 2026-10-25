import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app.lead_management import lead_source_webhooks as hooks
from app import lead_connection_setup as setup


@pytest.fixture
def configured(monkeypatch):
    cfg = Settings(_env_file=None, interakt_webhook_secret='interakt-fixture', meta_app_secret='meta-fixture',
        meta_verify_token='verify-fixture', meta_whatsapp_business_account_id='111', meta_whatsapp_phone_number_id='222',
        meta_page_id='333', meta_page_access_token='private-token', meta_lead_form_ids='444', meta_graph_version='v24.0')
    monkeypatch.setattr(hooks, 'get_settings', lambda: cfg)
    monkeypatch.setattr(hooks, 'allow', lambda *args: True)
    capture = Mock(return_value={'ok': True, 'id': 'lead'})
    monkeypatch.setattr(hooks, 'capture', capture)
    return cfg, capture


def signed(client, provider, payload, secret, header):
    body = json.dumps(payload).encode()
    signature = 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post('/api/lead-management/webhooks/' + provider, content=body,
        headers={header: signature, 'content-type': 'application/json'})


def interakt_event(text='Interested in Python'):
    return {'type': 'message_received', 'data': {
        'customer': {'channel_phone_number': '919876543210', 'traits': {'name': 'Alex'}},
        'message': {'id': 'event1', 'message': text}}}


def meta_event():
    return {'object': 'whatsapp_business_account', 'entry': [{'id': '111', 'changes': [{
        'field': 'messages', 'value': {'metadata': {'phone_number_id': '222'},
        'contacts': [{'wa_id': '919876543210', 'profile': {'name': 'Alex'}}],
        'messages': [{'id': 'wamid.1', 'from': '919876543210', 'type': 'text', 'text': {'body': 'Course enquiry'}}]}}]}]}


@pytest.mark.parametrize('provider,header', [('interakt','interakt-signature'), ('meta','x-hub-signature-256')])
def test_missing_or_wrong_signature_never_imports(configured, provider, header):
    _, capture = configured
    client = TestClient(app)
    for headers in ({}, {header: 'sha256=invalid'}):
        assert client.post('/api/lead-management/webhooks/' + provider, json={}, headers=headers).status_code == 401
    capture.assert_not_called()


def test_interakt_incoming_only_and_controls_ignored(configured):
    _, capture = configured
    client = TestClient(app)
    for text in ('STOP', 'START'):
        assert signed(client,'interakt',interakt_event(text),'interakt-fixture','interakt-signature').status_code == 200
    assert signed(client,'interakt',{'type':'message_api_delivered'},'interakt-fixture','interakt-signature').status_code == 200
    capture.assert_not_called()
    assert signed(client,'interakt',interakt_event(),'interakt-fixture','interakt-signature').status_code == 200
    body = capture.call_args.args[0]
    assert (body.name,body.phone,body.source) == ('Alex','+919876543210','WhatsApp')


def test_meta_verification_and_account_binding(configured):
    _, capture = configured
    client = TestClient(app)
    url='/api/lead-management/webhooks/meta'
    assert client.get(url,params={'hub.mode':'subscribe','hub.verify_token':'wrong','hub.challenge':'123'}).status_code==403
    response=client.get(url,params={'hub.mode':'subscribe','hub.verify_token':'verify-fixture','hub.challenge':'123'})
    assert response.status_code==200 and response.text=='123'
    event=meta_event();event['entry'][0]['id']='other-account'
    assert signed(client,'meta',event,'meta-fixture','x-hub-signature-256').status_code==403
    capture.assert_not_called()
    assert signed(client,'meta',meta_event(),'meta-fixture','x-hub-signature-256').status_code==200
    assert capture.call_args.args[0].source=='WhatsApp'


def test_meta_status_only_does_not_create_lead(configured):
    _, capture = configured
    event=meta_event(); del event['entry'][0]['changes'][0]['value']['messages']
    assert hooks.meta(event)==0
    capture.assert_not_called()


def test_lead_ads_allowed_forms_and_field_mapping(configured, monkeypatch):
    _, capture = configured
    lookup=Mock(return_value={'id':'555','form_id':'444','field_data':[
        {'name':'email','values':['alex@example.test']},{'name':'full_name','values':['Alex']}]})
    monkeypatch.setattr(hooks,'fetch_ad_lead',lookup)
    event={'object':'page','entry':[{'id':'333','changes':[{'field':'leadgen','value':{'page_id':'333','form_id':'999','leadgen_id':'555'}}]}]}
    assert hooks.meta(event)==0
    lookup.assert_not_called(); capture.assert_not_called()
    event['entry'][0]['changes'][0]['value']['form_id']='444'
    assert hooks.meta(event)==1
    assert capture.call_args.args[0].source=='Facebook'
    assert capture.call_args.args[0].email=='alex@example.test'
    lookup.side_effect=HTTPException(502,'Provider unavailable')
    with pytest.raises(HTTPException) as error: hooks.meta(event)
    assert error.value.status_code==502


def test_setup_is_admin_only_and_never_exposes_credentials(configured, monkeypatch):
    cfg,_=configured
    monkeypatch.setattr(setup,'get_settings',lambda:cfg)
    monkeypatch.setattr(setup,'default_tenant',lambda:'tenant')
    result=setup.setup('facebook',SimpleNamespace(tenant_id='tenant'))
    assert 'LEAD_PUBLIC_BASE_URL' in result['missing']
    assert not result['configured'] and not result['deliveryVerified']
    assert 'private-token' not in json.dumps(result)
    assert 'meta-fixture' not in json.dumps(result)
    client=TestClient(app)
    assert client.get('/api/lms/leads/integrations/setup/facebook').status_code==401
    assert client.post('/api/lms/leads/integrations/check/facebook').status_code==401


def test_public_base_requires_https(monkeypatch):
    for url in ('http://localhost:8000','https://localhost','https://user:pass@example.com','https://example.com?secret=x'):
        assert setup.public_base(Settings(_env_file=None,lead_public_base_url=url))==''
    assert setup.public_base(Settings(_env_file=None,lead_public_base_url='https://api.example.com/'))=='https://api.example.com'


def test_save_retains_blank_secret_and_rejects_arbitrary_settings(monkeypatch):
    from app import lead_connection_store as store
    cfg=Settings(_env_file=None,intake_api_key='existing-secret',lead_public_base_url='https://api.example.test')
    monkeypatch.setattr(setup,'get_settings',lambda:cfg)
    monkeypatch.setattr(setup,'default_tenant',lambda:'tenant')
    saved=Mock();monkeypatch.setattr(store,'save_settings',saved)
    user=SimpleNamespace(tenant_id='tenant')
    result=setup.save('website',setup.ConnectionForm(values={'intake_api_key':'','lead_public_base_url':'https://api.example.test'}),user)
    assert 'intake_api_key' not in saved.call_args.args[1]
    assert 'existing-secret' not in json.dumps(result)
    assert result['fields'][0]['saved'] and result['fields'][0]['value']==''
    for values in ({'lms_database_url':'malicious'}, {'lead_public_base_url':'http://localhost:8000'}):
        with pytest.raises(HTTPException) as error: setup.save('website',setup.ConnectionForm(values=values),user)
        assert error.value.status_code==422


def test_storage_cipher_does_not_expose_credentials(monkeypatch):
    from cryptography.fernet import Fernet
    from app import lead_connection_store as store
    cfg=Settings(_env_file=None,lead_connection_encryption_key=Fernet.generate_key().decode())
    monkeypatch.setattr(store,'base_settings',lambda:cfg)
    ciphertext=store.cipher().encrypt(b'{"intake_api_key":"fixture-private"}').decode()
    assert 'fixture-private' not in ciphertext
    assert store.decode(ciphertext)['intake_api_key']=='fixture-private'
    monkeypatch.setattr(store,'base_settings',lambda:Settings(_env_file=None,lead_connection_encryption_key=Fernet.generate_key().decode()))
    with pytest.raises(HTTPException) as error: store.decode(ciphertext)
    assert error.value.status_code==503


def test_save_route_requires_admin():
    assert TestClient(app).put('/api/lms/leads/integrations/setup/website',json={'values':{'intake_api_key':'test'}}).status_code==401
