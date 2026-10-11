from types import SimpleNamespace
from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.lead_management import template_provider as provider
from app.lead_management.templates import CreateBody,SubmitBody,status


def test_approval_unwrapped_and_wrapped_responses():
    raw=dict(status='received',category='UTILITY',name='fixture',rejection_reason='')
    assert provider.approval(raw)==provider.approval({'whatsapp':raw})
    assert status(provider.approval(raw)['status'])=='pending'
    assert status('unsubmitted')=='draft'
    assert provider.approval({})['status']=='unknown'


def test_variables_nested_order_and_samples():
    assert provider.variable_names(dict(types={'a':['{{ 1 }} {{name}}',{'nested':'{{1}} {{name}}'}]},variables={'extra':'value','name':'x'}))==['1','name','extra']


@pytest.mark.parametrize('url',['https://example.test/v1/Content','https://content.twilio.com.evil.test/v1/Content','http://content.twilio.com/v1/Content','https://user@content.twilio.com/v1/Content','https://content.twilio.com/other'])
def test_provider_does_not_forward_credentials_to_pagination_hosts(url):
    with patch.object(provider.httpx,'Client') as client,pytest.raises(HTTPException):provider.request(url)
    client.assert_not_called()


def test_provider_failure_hides_secret_body_and_network_details():
    config=SimpleNamespace(twilio_account_sid='fixture',twilio_auth_token='secret')
    with patch.object(provider,'get_settings',return_value=config),patch.object(provider.httpx,'Client') as client:
        client.return_value.__enter__.return_value.request.return_value=httpx.Response(401,text='secret')
        with pytest.raises(HTTPException) as error:provider.request('/Content')
        assert 'secret' not in error.value.detail
        client.return_value.__enter__.return_value.request.side_effect=httpx.ConnectError('secret')
        with pytest.raises(HTTPException) as error:provider.request('/Content')
        assert 'secret' not in error.value.detail


def test_pagination_completes_or_fails_without_partial_success():
    sid='HX'+'1'*32
    with patch.object(provider,'request',side_effect=[{'contents':[{'sid':sid}],'meta':{'next_page_url':'https://content.twilio.com/v1/Content?Page=1'}},{'contents':[]}]) as request:
        assert len(provider.list_templates())==1
        assert request.call_count==2
    with patch.object(provider,'request',return_value={'contents':[],'meta':{'next_page_url':'/Content?PageSize=100'}}),pytest.raises(HTTPException):provider.list_templates()


@pytest.mark.parametrize('model,body',[(CreateBody,{'friendlyName':'','types':{'twilio/text':{}}}),(CreateBody,{'friendlyName':'x','types':{}}),(SubmitBody,{'category':'unknown','name':'hello'}),(SubmitBody,{'category':'UTILITY','name':'Bad name'})])
def test_invalid_template_requests(model,body):
    with pytest.raises(ValidationError):model(**body)
