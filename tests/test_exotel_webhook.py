from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.config import Settings
from app.lead_management import exotel_provider,exotel_webhook as webhook

CFG=Settings(_env_file=None,exotel_sid='fixture-account',exotel_api_key='fixture-key',exotel_api_token='fixture-token',exotel_virtual_number='+918047185000',exotel_webhook_base_url='https://example.test/webhooks/exotel')
SID='a'*32


def test_call_verification_is_account_bound_and_drops_provider_errors():
    with patch.object(exotel_provider,'configured',return_value=CFG),patch.object(exotel_provider.httpx,'get') as get:
        get.return_value=httpx.Response(200,json={'Call':{'Sid':SID,'AccountSid':'wrong'}},request=httpx.Request('GET','https://example.test'))
        with pytest.raises(HTTPException):exotel_provider.details(SID)
        get.return_value=httpx.Response(200,json={'Call':{'Sid':SID,'AccountSid':CFG.exotel_sid}},request=httpx.Request('GET','https://example.test'))
        assert exotel_provider.details(SID)['Sid']==SID
        assert get.call_args.kwargs['follow_redirects'] is False
        assert get.call_args.args[0].startswith('https://api.in.exotel.com/v1/Accounts/')


def test_callback_uses_verified_details_not_unsigned_payload():
    client=TestClient(app)
    call={'Sid':SID,'AccountSid':CFG.exotel_sid,'Status':'completed'}
    with patch.object(exotel_provider,'configured',return_value=CFG),patch.object(exotel_provider,'details',return_value=call) as details,patch.object(webhook,'default_tenant',return_value='fixture-tenant'),patch.object(webhook,'process') as process:
        result=client.post('/api/lead-management/webhooks/exotel/status',json={'CallSid':SID,'From':'+19000000000','RecordingUrl':'http://127.0.0.1/secret'})
        assert result.status_code==200
        details.assert_called_once_with(SID);process.assert_called_once_with('fixture-tenant',call)
        details.reset_mock()
        assert client.get('/api/lead-management/webhooks/exotel/inbound?CallSid=../../secret').status_code==200
        details.assert_not_called()


@pytest.mark.parametrize('raw,expected',[('09876543210','+919876543210'),('0919876543210','+919876543210'),('+919876543210','+919876543210'),('9876543210','+919876543210'),('null',None)])
def test_phone_normalization(raw,expected):
    assert webhook.phone(raw)==expected


def test_recording_origins():
    for url in ('http://recordings.exotel.com/a','https://recordings.exotel.com.evil.test/a','https://user:secret@recordings.exotel.com/a','https://s3-ap-southeast-1.amazonaws.com/private/a'):assert webhook.recording(url) is None
    assert webhook.recording('https://s3-ap-southeast-1.amazonaws.com/exotelrecordings/account/a.mp3')
    assert webhook.recording('https://recordings.exotel.com/account/a.mp3')
