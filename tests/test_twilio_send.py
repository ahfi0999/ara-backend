import json
from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.config import Settings
from app.lead_management import twilio_provider as provider
from app.lead_management.inbox_send import MessageBody,SendBody


def config():return Settings(_env_file=None,twilio_account_sid='AC'+'1'*32,twilio_auth_token='fixture',twilio_sms_from='+919000000001',twilio_whatsapp_from='+919000000002',twilio_webhook_url='https://example.test/api/webhooks/twilio')


@pytest.mark.parametrize('payload',[{}, {'body':' '},{'body':'x','mediaAssetIds':['invalid']},{'body':'x','contentSid':'invalid'},{'body':'x','mediaAssetIds':['00000000-0000-0000-0000-000000000001']*2},{'contentSid':'HX'+'1'*32,'mediaAssetIds':['00000000-0000-0000-0000-000000000001']}])
def test_invalid_message_payload_is_rejected(payload):
    with pytest.raises(ValidationError):MessageBody(**payload)


def test_provider_template_omits_freeform_body_and_media():
    with patch.object(provider.httpx,'post',return_value=httpx.Response(201,json={'sid':'SMfixture'})) as post:
        result=provider.send(config(),'whatsapp','+919000000003','ignored',['ignored'], 'HX'+'1'*32,{'1':'Course'})
        assert result.ok and result.sid=='SMfixture'
        options=post.call_args.kwargs;form=options['data']
        assert form['From']=='whatsapp:+919000000002' and form['To']=='whatsapp:+919000000003'
        assert 'Body' not in form and 'MediaUrl' not in form
        assert json.loads(form['ContentVariables'])=={'1':'Course'}
        assert options['follow_redirects'] is False and options['timeout']==5


def test_provider_freeform_and_explicit_rejection():
    with patch.object(provider.httpx,'post',return_value=httpx.Response(400,json={'code':63016,'message':'private diagnostic'})) as post:
        result=provider.send(config(),'sms','+919000000003','Hello',['https://example.test/1','https://example.test/2'])
        assert not result.ok and not result.uncertain and result.error_code=='63016'
        assert 'private diagnostic' not in result.error_message
        assert post.call_args.kwargs['data']['MediaUrl']==['https://example.test/1','https://example.test/2']


def test_provider_timeout_is_uncertain_without_retry():
    with patch.object(provider.httpx,'post',side_effect=httpx.ReadTimeout('private diagnostic')) as post:
        result=provider.send(config(),'sms','+919000000003','Hello')
        assert result.uncertain and not result.ok and post.call_count==1


@pytest.mark.parametrize('channel,mime,size',[('sms','application/pdf',1),('sms','image/jpeg',5*1024*1024+1),('whatsapp','image/gif',1),('whatsapp','video/mp4',16*1024*1024+1),('whatsapp','application/pdf',100*1024*1024+1)])
def test_channel_media_limits(channel,mime,size):
    with pytest.raises(HTTPException):provider.validate_media(channel,mime,size)


def test_supported_media_is_accepted():
    provider.validate_media('sms','image/png',500)
    provider.validate_media('whatsapp','application/pdf',100*1024*1024)
