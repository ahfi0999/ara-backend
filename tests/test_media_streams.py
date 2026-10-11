import asyncio
import hashlib
import hmac
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from app.config import Settings
from app.lead_management import media_streams as media,gmail_provider as gmail


def config():
    return Settings(_env_file=None,twilio_account_sid='ACfixture',twilio_auth_token='fixture-secret',
        exotel_api_key='call-key',exotel_api_token='call-token',blob_read_write_token='vercel_blob_rw_fixture_secret')


def test_signed_links_bind_asset_tenant_and_expiry():
    with patch.object(media,'get_settings',side_effect=config),patch.object(media.time,'time',return_value=1000):
        signature=hmac.new(b'fixture-secret',b'asset|tenant|1100000',hashlib.sha256).hexdigest()
        assert media.signature_valid('asset',1100000,signature,'tenant')
        assert not media.signature_valid('other',1100000,signature,'tenant')
        assert not media.signature_valid('asset',1100000,signature,'other')
        assert not media.signature_valid('asset',999999,signature,'tenant')
        assert not media.signature_valid('asset',2000000,signature,'tenant')
        assert not media.signature_valid('asset',1100000,'x'*64,'tenant')


@pytest.mark.parametrize('url,source',[
    ('http://api.twilio.com/file','twilio_inbound'),('https://evil.test/file','twilio_inbound'),
    ('https://api.twilio.com/2010-04-01/Accounts/OTHER/Messages/a','twilio_inbound'),
    ('https://recordings.exotel.com.evil.test/file','exotel_recording'),('https://127.0.0.1/file','exotel_recording')])
def test_provider_auth_never_goes_to_unapproved_origins(url,source):
    with patch.object(media,'get_settings',side_effect=config),pytest.raises(HTTPException):media.request_auth(url,source)


async def response_bytes(response):return b''.join([part async for part in response.body_iterator])


def test_stream_redirect_drops_provider_credentials_and_forwards_only_safe_headers():
    requests=[]
    def handler(request):
        requests.append(request)
        if request.url.host=='api.twilio.com':return httpx.Response(302,headers={'location':'https://media.twiliocdn.com/file'})
        return httpx.Response(200,content=b'fixture-bytes')
    client=httpx.Client(transport=httpx.MockTransport(handler))
    meta=dict(source='twilio_inbound',blob_url='https://api.twilio.com/2010-04-01/Accounts/ACfixture/Messages/SMfixture/Media/MEfixture',filename='safe\r\nname.pdf',content_type='application/pdf')
    with patch.object(media,'get_settings',side_effect=config),patch.object(media.httpx,'Client',return_value=client):
        result=media.stream_file(meta,'tenant')
        assert asyncio.run(response_bytes(result))==b'fixture-bytes'
    assert requests[0].headers['authorization'].startswith('Basic ')
    assert 'authorization' not in requests[1].headers
    assert '\r' not in result.headers['content-disposition'] and '%0D' in result.headers['content-disposition']
    assert result.headers['cache-control']=='private, no-store'
    assert client.is_closed


def test_redirect_to_local_network_is_rejected_before_fetch():
    seen=[]
    def handler(request):
        seen.append(request)
        return httpx.Response(302,headers={'location':'http://127.0.0.1/private'})
    client=httpx.Client(transport=httpx.MockTransport(handler))
    meta=dict(source='exotel_recording',blob_url='https://recordings.exotel.com/file',filename='call.mp3',content_type='audio/mpeg')
    with patch.object(media,'get_settings',side_effect=config),patch.object(media.httpx,'Client',return_value=client),pytest.raises(HTTPException):media.stream_file(meta,'tenant')
    assert len(seen)==1 and client.is_closed


def test_gmail_locator_is_encoded_and_mailbox_context_is_preserved():
    response=httpx.Response(200,json={'data':'Zml4dHVyZQ','size':7},request=httpx.Request('GET','https://gmail.googleapis.com'))
    from contextlib import nullcontext
    with patch.object(gmail,'account_token',return_value='fixture-token') as token,patch.object(gmail.httpx,'stream',return_value=nullcontext(response)) as stream:
        result=gmail.attachment('tenant','gmail://00000000-0000-0000-0000-000000000001/message?query/attachment#fragment','user')
        assert result==b'fixture'
        assert token.call_args.args[0]=='tenant' and token.call_args.args[2]=='user'
        assert stream.call_args.args[1].endswith('/message%3Fquery/attachments/attachment%23fragment')
