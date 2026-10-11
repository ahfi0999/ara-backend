from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from app.config import Settings
from app.lead_management import exotel_provider as provider,exotel_calls as calls


def config(**overrides):
    values=dict(_env_file=None,exotel_sid='fixture',exotel_api_key='fixture-key',exotel_api_token='fixture-token',
        exotel_virtual_number='+918000000000',exotel_webhook_base_url='https://example.test/api/webhooks/exotel')
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize('overrides',[{'exotel_subdomain':'evil.example'},{'exotel_webhook_base_url':'http://example.test'}, {'exotel_api_token':''},{'exotel_virtual_number':'123'}])
def test_unconfigured_or_unsafe_provider_is_rejected(overrides):
    with patch.object(provider,'get_settings',return_value=config(**overrides)),pytest.raises(HTTPException) as err:provider.configured()
    assert err.value.status_code==503


def test_call_contract_and_no_redirects():
    response=httpx.Response(200,json={'Call':{'Sid':'fixture-call'}})
    with patch.object(provider.httpx,'post',return_value=response) as post:
        result=provider.initiate(config(),'+919000000001','+919000000002','fixture-work')
        assert result.ok and result.call_sid=='fixture-call'
        assert post.call_args.args==('https://api.in.exotel.com/v1/Accounts/fixture/Calls/connect',)
        args=post.call_args.kwargs
        assert args['follow_redirects'] is False and args['timeout']==8
        assert args['data']['From']=='+919000000001' and args['data']['To']=='+919000000002'
        assert args['data']['StatusCallbackEvents']==['terminal','answered']
        assert args['data']['StatusCallback'].endswith('/webhooks/exotel/status')


@pytest.mark.parametrize('status,payload,uncertain',[(400,{'RestException':{'Message':'private diagnostic'}},False),(503,{},True),(200,{},True)])
def test_rejected_and_uncertain_provider_results(status,payload,uncertain):
    with patch.object(provider.httpx,'post',return_value=httpx.Response(status,json=payload)):
        result=provider.initiate(config(),'from','to',None)
        assert not result.ok and result.uncertain is uncertain
        assert 'private diagnostic' not in result.error_message


def test_timeout_is_uncertain_and_does_not_retry():
    with patch.object(provider.httpx,'post',side_effect=httpx.ReadTimeout('private gateway value')) as post:
        result=provider.initiate(config(),'from','to',None)
        assert not result.ok and result.uncertain
        assert 'private gateway' not in result.error_message
        assert post.call_count==1


def test_call_rate_limit_is_per_user_and_expires():
    calls._hits.clear()
    try:
        with patch.object(calls,'monotonic',return_value=100):
            for _ in range(30):calls.reserve('user')
            with pytest.raises(HTTPException) as err:calls.reserve('user')
            assert err.value.status_code==429
            calls.reserve('other-user')
        with patch.object(calls,'monotonic',return_value=161):calls.reserve('user')
    finally:calls._hits.clear()
