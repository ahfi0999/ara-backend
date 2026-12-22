from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.auth import authenticate, Principal
from app import ai_helper, ai_provider


def test_limit_is_subject_scoped_and_expires():
    ai_helper._usage.clear()
    with patch.object(ai_helper, 'monotonic', return_value=100):
        assert [ai_helper.reserve('one') for _ in range(10)] == list(range(9,-1,-1))
        with pytest.raises(HTTPException) as error:
            ai_helper.reserve('one')
        assert error.value.status_code == 429
        assert ai_helper.reserve('two') == 9
    with patch.object(ai_helper, 'monotonic', return_value=701):
        assert ai_helper.reserve('one') == 9
    ai_helper._usage.clear()


def test_provider_uses_verified_identity_and_preserves_model_without_echoing_failure():
    app.dependency_overrides[authenticate] = lambda: Principal(subject='verified-learner', permissions=frozenset(['read:my-training']))
    provider=Mock(status_code=200)
    provider.json.return_value={'choices':[{'message':{'content':'**Fixture answer**'}}]}
    try:
        with patch.object(ai_provider,'_stored',return_value=None), patch.object(ai_provider,'get_settings',return_value=SimpleNamespace(openai_api_key='fixture-key')), patch.object(ai_provider.httpx,'post',return_value=provider) as post, TestClient(app) as client:
            response=client.post('/api/lms/utils/kona-ai',json={'question':'Explain classes'})
            assert response.json()=={'answer':'**Fixture answer**'}
            payload=post.call_args.kwargs['json']
            assert payload['model']=='gpt-4' and payload['user']=='verified-learner'
            assert client.post('/api/lms/utils/kona-ai',json={'question':'x','user':'other'}).status_code==422
            post.side_effect=RuntimeError('fixture-secret-provider-error')
            response=client.post('/api/lms/utils/kona-ai',json={'question':'Explain functions'})
            assert response.status_code==503 and 'fixture-secret' not in response.text
        app.dependency_overrides[authenticate]=lambda: Principal(subject='denied',permissions=frozenset())
        with TestClient(app) as client:
            assert client.post('/api/lms/utils/kona-ai',json={'question':'Explain classes'}).status_code==403
    finally:
        app.dependency_overrides.clear()
        ai_helper._usage.clear()
