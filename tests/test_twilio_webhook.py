import base64
import hashlib
import hmac
from unittest.mock import patch
from urllib.parse import urlencode
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app.lead_management import twilio_webhook as webhook


def test_signature_includes_unknown_provider_fields_and_exact_configured_url():
    form={'Body':'Hello + नमस्ते','MessageSid':'SM'+'1'*32,'FutureField':'new'}
    url='https://example.test/api/webhooks/twilio'
    signature=base64.b64encode(hmac.new(b'fixture',(url+''.join(k+form[k] for k in sorted(form))).encode(),hashlib.sha1).digest()).decode()
    assert webhook.signature_valid(signature,url,form,'fixture')
    assert not webhook.signature_valid(signature,url+'/',form,'fixture')
    assert not webhook.signature_valid(signature,url,dict(form,Body='Tampered'),'fixture')
    assert not webhook.signature_valid('é',url,form,'fixture')


def test_unsigned_and_oversized_webhooks_never_touch_database():
    cfg=Settings(_env_file=None,twilio_auth_token='fixture',twilio_webhook_url='https://example.test/api/webhooks/twilio')
    webhook._hits.clear()
    with patch.object(webhook,'get_settings',return_value=cfg),patch.object(webhook,'process') as process:
        client=TestClient(app)
        assert client.post('/api/lead-management/webhooks/twilio',data={'Body':'Fake'}).status_code==403
        assert client.post('/api/lead-management/webhooks/twilio',content='x'*(1024*1024+1),headers={'content-type':'application/x-www-form-urlencoded'}).status_code==413
        assert client.post('/api/lead-management/webhooks/twilio',json={'Body':'Fake'}).status_code==415
        process.assert_not_called()
    webhook._hits.clear()


def test_signed_raw_form_reaches_parser_without_a_sign_in_session():
    cfg=Settings(_env_file=None,twilio_auth_token='fixture',twilio_webhook_url='https://example.test/api/webhooks/twilio')
    form={'Body':'Hello + world','ExtraField':'forward compatible'}
    signature=base64.b64encode(hmac.new(b'fixture',(cfg.twilio_webhook_url+''.join(k+form[k] for k in sorted(form))).encode(),hashlib.sha1).digest()).decode()
    with patch.object(webhook,'get_settings',return_value=cfg),patch.object(webhook,'process') as process:
        result=TestClient(app).post('/api/lead-management/webhooks/twilio',content=urlencode(form),headers={'content-type':'application/x-www-form-urlencoded','x-twilio-signature':signature})
        assert result.status_code==200 and result.content==b''
        process.assert_called_once_with(form)
    webhook._hits.clear()
