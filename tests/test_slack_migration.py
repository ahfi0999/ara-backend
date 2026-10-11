from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.lead_management.slack_api import call_api,all_items,post_destination
from app.lead_management.slack_rules import RuleCreate,RulePatch
from app.lead_management.slack_targets import TargetBody
from app.lead_management.slack_share import render,money,ShareBody


@pytest.mark.parametrize('model,body',[
    (RuleCreate,{'name':'X','eventType':'lead.created','webhookUrl':'https://example.test/hooks'}),
    (RulePatch,{'enabled':None}),(RulePatch,{'enabled':'false'}),(RulePatch,{'name':' '}),
    (RulePatch,{'filter':['bad']}),(TargetBody,{'surface':'leads','fieldKeys':['bot_token']}),
    (TargetBody,{'surface':'leads','enabled':'true'}),
])
def test_invalid_slack_settings(model,body):
    with pytest.raises(ValidationError):model.model_validate(body)


def test_cursor_pagination_is_complete_and_repeated_cursor_fails():
    with patch('app.lead_management.slack_api.call_api',side_effect=[{'channels':[{'id':'C1'}],'response_metadata':{'next_cursor':'page2'}},{'channels':[{'id':'C2'}]}]) as api:
        assert all_items('fixture','channel')==[{'id':'C1'},{'id':'C2'}]
        assert api.call_args.kwargs['params']['cursor']=='page2'
    with patch('app.lead_management.slack_api.call_api',return_value={'members':[],'response_metadata':{'next_cursor':'repeated'}}):
        with pytest.raises(HTTPException,match='pagination'):all_items('fixture','user')


def test_provider_timeout_and_rate_limit_do_not_expose_tokens():
    with patch('app.lead_management.slack_api.httpx.Client') as client:
        connection=client.return_value.__enter__.return_value
        connection.request.side_effect=httpx.ConnectError('fixture-secret')
        with pytest.raises(HTTPException) as error:call_api('auth.test','fixture-secret',{})
        assert 'fixture-secret' not in error.value.detail
        connection.request.side_effect=None
        connection.request.return_value.status_code=429
        connection.request.return_value.headers={'retry-after':'45'}
        with pytest.raises(HTTPException) as error:call_api('auth.test','fixture-secret',{})
        assert error.value.status_code==429 and error.value.headers['Retry-After']=='45'


def test_shares_chunk_fields_and_keep_money_and_zero_score():
    record={'number':'LEAD-1','name':'Fixture','phone':'123','phoneCountryCode':'+91','email':'x@example.test','city':'City','program':'Program','source':'Web','advisorName':'Advisor','stage':'new','rating':'hot','score':0,'heat':'hot','value':'123456.78'}
    from app.lead_management.slack_targets import CATALOG
    target={'field_keys':[row['key'] for row in CATALOG['fields']['leads']],'header_template':None}
    payload=render('leads',record,target,'Follow up','Fixture actor')
    assert money('123456.78')=='₹1,23,456.78' and money('1000')=='₹1,000'
    fields=[block['fields'] for block in payload['blocks'] if 'fields' in block]
    assert len(fields)==2 and len(fields[0])==10
    assert any(field['text']=='*Score*\n0' for group in fields for field in group)
    assert payload['blocks'][-2]['elements'][0]['url'].endswith('/records/LEAD-1')
    with pytest.raises(ValidationError):ShareBody(destination={'kind':'channel','id':'bad url'})


def test_channel_share_joins_and_retries_once_but_dm_opens_first():
    with patch('app.lead_management.slack_api.call_api',side_effect=[HTTPException(502,'Slack chat.postMessage: not_in_channel'),{'ok':True},{'channel':'C1','ts':'1.0'}]) as api:
        assert post_destination('fixture',{'kind':'channel','id':'C1'},{'text':'Fixture','blocks':[]})['ts']=='1.0'
        assert [call.args[0] for call in api.call_args_list]==['chat.postMessage','conversations.join','chat.postMessage']
    with patch('app.lead_management.slack_api.call_api',side_effect=[{'channel':{'id':'D1'}},{'channel':'D1','ts':'1.1'}]) as api:
        post_destination('fixture',{'kind':'user','id':'U1'},{'text':'Fixture','blocks':[]})
        assert api.call_args.args[2]['channel']=='D1'
