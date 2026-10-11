from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from app.config import Settings
from app.lead_management import agent_provider
from app.lead_management.agent_actions import Score

CFG=Settings(_env_file=None,anthropic_api_key='fixture',anthropic_model='fixture-model')
OUTPUT=dict(score=75,scoreLabel='Warm lead',scoreDesc='Call about the demo',signals=[dict(text='Requested demo',weight='+10',kind='pos')])


def test_structured_result_is_validated_and_credentials_do_not_follow_redirects():
    payload=dict(stop_reason='tool_use',content=[dict(type='tool_use',name='lead_score',input=OUTPUT)],usage=dict(input_tokens=10,output_tokens=20))
    with patch.object(agent_provider,'configured',return_value=CFG),patch.object(agent_provider.httpx,'post',return_value=httpx.Response(200,json=payload,request=httpx.Request('POST','https://api.anthropic.com/v1/messages'))) as post:
        result=agent_provider.structured('System','Fixture',Score,'lead_score')
        assert result.output.score==75 and result.tokens_in==10
        assert post.call_args.kwargs['follow_redirects'] is False
        assert post.call_args.kwargs['json']['tools'][0]['input_schema']['additionalProperties'] is False


@pytest.mark.parametrize('output',[dict(OUTPUT,score=101),dict(OUTPUT,score=True),dict(OUTPUT,signals=[]),dict(OUTPUT,scoreDesc=' '),dict(OUTPUT,unknown='bad')])
def test_invalid_model_output_never_reaches_writes(output):
    payload=dict(stop_reason='tool_use',content=[dict(type='tool_use',name='lead_score',input=output)])
    with patch.object(agent_provider,'configured',return_value=CFG),patch.object(agent_provider.httpx,'post',return_value=httpx.Response(200,json=payload,request=httpx.Request('POST','https://api.anthropic.com/v1/messages'))):
        with pytest.raises(HTTPException):agent_provider.structured('System','Fixture',Score,'lead_score')
