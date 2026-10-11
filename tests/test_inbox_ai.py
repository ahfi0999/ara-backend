import json
from unittest.mock import patch

import httpx
import pytest

from app.config import Settings
from app.lead_management import inbox_ai_provider as provider


def test_redaction_removes_identifiers_secrets_money_and_links():
    value = 'Aarav Mehta aarav@example.test +919876543210 INR 149,000 fees: 500 password=hidden https://example.test/private'
    result = provider.redact(value, ('Aarav Mehta',))
    for secret in ('Aarav', 'aarav@', '9876543210', '149,000', '500', 'hidden', 'https:'):
        assert secret not in result
    assert provider.redact('abcdef', limit=3) == 'abc'
    assert provider.redact(None) == ''


@pytest.mark.parametrize('flag,key,expected', [('false','fixture',False),('0','fixture',False),('true','',True),('1','',True),('','',False),('','fixture',True)])
def test_feature_flag(flag,key,expected):
    with patch.object(provider,'get_settings',return_value=Settings(_env_file=None,inbox_ai_assist_enabled=flag,openai_api_key=key)):
        assert provider.enabled() is expected


def test_provider_contract_uses_structured_nonstored_draft():
    payload = {'status':'completed','output':[{'content':[{'type':'output_text','text':json.dumps(dict(body='Please confirm your preferred time.',rationale='Asks for the missing time.',confidence=80))}]}]}
    response = httpx.Response(200,json=payload,request=httpx.Request('POST','https://api.openai.com/v1/responses'))
    with patch.object(provider,'get_settings',return_value=Settings(_env_file=None,openai_api_key='fixture',openai_inbox_model='configured-model')),patch.object(provider.httpx,'post',return_value=response) as post:
        assert provider.draft_reply({'channel':'sms'}).confidence == 80
        args = post.call_args.kwargs
        assert post.call_args.args == ('https://api.openai.com/v1/responses',)
        assert args['follow_redirects'] is False and args['timeout'] == 30
        body=args['json']
        assert body['model']=='configured-model' and body['store'] is False
        assert body['text']['format']['strict'] is True
        assert body['text']['format']['schema']['additionalProperties'] is False


@pytest.mark.parametrize('payload', [
    {'status':'incomplete','output_text':'{}'},
    {'output':[{'content':[{'type':'refusal','refusal':'No'}]}]},
    {'output_text':'not json'},
    {'output_text':json.dumps(dict(body='Hi',rationale='Reason',confidence=True))},
    {'output_text':json.dumps(dict(body=' ',rationale='Reason',confidence=50))},
    {'output_text':json.dumps(dict(body='Hi',rationale='Reason',confidence=101))},
])
def test_bad_provider_output_is_rejected(payload):
    response=httpx.Response(200,json=payload,request=httpx.Request('POST','https://api.openai.com/v1/responses'))
    with patch.object(provider,'get_settings',return_value=Settings(_env_file=None,openai_api_key='fixture')),patch.object(provider.httpx,'post',return_value=response):
        with pytest.raises(ValueError):provider.draft_reply({})
