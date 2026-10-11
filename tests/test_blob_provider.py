import base64
import hashlib
import hmac
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from app.config import Settings
from app.lead_management import blob_provider as blob

TOKEN='vercel_blob_rw_fixture_test-secret'


def config():return Settings(_env_file=None,blob_read_write_token=TOKEN)


def test_client_token_has_only_bounded_upload_authority():
    path='tenants/tenant/user/0123456789abcdef-file.pdf'
    with patch.object(blob,'get_settings',side_effect=config),patch.object(blob.time,'time',return_value=1000):
        token=blob.client_token(path)
    encoded=token.removeprefix('vercel_blob_client_fixture_')
    signature,payload=base64.b64decode(encoded).decode().split('.')
    assert hmac.compare_digest(signature,hmac.new(TOKEN.encode(),payload.encode(),hashlib.sha256).hexdigest())
    data=json.loads(base64.b64decode(payload))
    assert data['pathname']==path and data['validUntil']==4600000
    assert data['maximumSizeInBytes']==100*1024*1024 and data['allowOverwrite'] is False
    assert 'text/html' not in data['allowedContentTypes'] and 'application/pdf' in data['allowedContentTypes']
    assert TOKEN not in token and 'onUploadCompleted' not in data


@pytest.mark.parametrize('path',['tenants/other/user/0123456789abcdef-file.pdf','tenants/tenant/other/0123456789abcdef-file.pdf','tenants/tenant/user/../secret','tenants/tenant/user/file.pdf','tenants/tenant/user/0123456789abcdef-x/../file'])
def test_upload_paths_bind_user_and_tenant(path):
    with pytest.raises(HTTPException):blob.validate_path(path,'tenant','user')


@pytest.mark.parametrize('url',['http://fixture.public.blob.vercel-storage.com/x','https://evil.test/x','https://other.public.blob.vercel-storage.com/x','https://fixture.public.blob.vercel-storage.com:bad/x','https://key@fixture.public.blob.vercel-storage.com/x','https://fixture.public.blob.vercel-storage.com/x?token=bad'])
def test_storage_urls_fail_closed(url):
    with patch.object(blob,'get_settings',side_effect=config),pytest.raises(HTTPException):blob.validate_url(url)


def test_head_uses_control_api_and_never_forwards_credentials_to_file_url():
    url='https://fixture.public.blob.vercel-storage.com/tenants/fixture/file.pdf'
    response=httpx.Response(200,json={'pathname':'tenants/fixture/file.pdf'},request=httpx.Request('GET','https://vercel.com/api/blob'))
    with patch.object(blob,'get_settings',side_effect=config),patch.object(blob.httpx,'get',return_value=response) as get:
        assert blob.head(url)['pathname']=='tenants/fixture/file.pdf'
        assert get.call_args.args==('https://vercel.com/api/blob',)
        assert get.call_args.kwargs['params']=={'url':url}
        assert get.call_args.kwargs['follow_redirects'] is False
