"""Admin -> Setup -> AI: any provider, the key never leaves the server, and it must work before it is saved."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import ai_provider as m
from app.auth import Principal, authenticate

ADMIN = Principal(subject='admin-1', permissions=frozenset(['admin:dashboards']))
KEY = 'sk-fixture-secret-1234'


def reply(status=200, body=None):
    response = Mock(status_code=status)
    response.json.return_value = body if body is not None else {}
    return response


def test_claude_and_openai_style_requests(monkeypatch):
    sent = []
    def post(url, **kwargs):
        sent.append((url, kwargs))
        if 'anthropic' in url:
            return reply(body={'content': [{'type': 'text', 'text': ' Hello '}]})
        return reply(body={'choices': [{'message': {'content': 'Hi'}}]})
    monkeypatch.setattr(m.httpx, 'post', post)

    claude = {'provider': 'anthropic', 'model': 'claude-haiku-5-5', 'key': KEY}
    assert m.complete('sys', 'prompt', config=claude, user='u1') == 'Hello'
    url, call = sent[-1]
    assert url == 'https://api.anthropic.com/v1/messages'
    assert call['headers']['x-api-key'] == KEY and call['headers']['anthropic-version']
    assert call['json'] == {'model': 'claude-haiku-5-5', 'max_tokens': 600, 'system': 'sys',
                            'messages': [{'role': 'user', 'content': 'prompt'}], 'metadata': {'user_id': 'u1'}}

    assert m.complete('sys', 'prompt', config={'provider': 'groq', 'model': 'llama', 'key': KEY}, user='u1') == 'Hi'
    url, call = sent[-1]
    assert url == 'https://api.groq.com/openai/v1/chat/completions'
    # Only fields every OpenAI-style provider accepts: no token limit, temperature or user.
    assert call['json'] == {'model': 'llama', 'messages': [{'role': 'system', 'content': 'sys'},
                                                           {'role': 'user', 'content': 'prompt'}]}
    assert call['headers']['Authorization'] == 'Bearer ' + KEY

    m.complete('s', 'p', config={'provider': 'openai', 'model': 'gpt-x', 'key': KEY}, user='u1')
    assert sent[-1][0] == 'https://api.openai.com/v1/chat/completions' and sent[-1][1]['json']['user'] == 'u1'
    m.complete('s', 'p', config={'provider': 'other', 'model': 'x', 'key': KEY, 'baseUrl': 'https://ai.example.com/v1/'})
    assert sent[-1][0] == 'https://ai.example.com/v1/chat/completions'


@pytest.mark.parametrize('address', ['http://ai.example.com/v1', 'https://localhost/v1', 'https://10.0.0.5/v1',
                                     'https://169.254.169.254/latest', 'https://box.internal/v1', ''])
def test_other_provider_needs_a_public_https_address(address):
    with pytest.raises(HTTPException) as error:
        m.complete('s', 'p', config={'provider': 'other', 'model': 'x', 'key': KEY, 'baseUrl': address})
    assert error.value.status_code == 400


def test_provider_errors_are_explained_without_echoing_the_request(monkeypatch):
    config = {'provider': 'openai', 'model': 'gpt-x', 'key': KEY}
    for status, body, code, words in [(401, {}, 400, 'rejected this key'), (404, {}, 400, 'does not offer this model'),
                                      (429, {}, 429, 'run out of credit'),
                                      (400, {'error': {'message': 'Your credit balance is too low'}}, 400, 'credit balance'),
                                      (500, {}, 502, '(500)')]:
        monkeypatch.setattr(m.httpx, 'post', lambda url, **k: reply(status, body))
        with pytest.raises(HTTPException) as error:
            m.complete('s', 'p', config=config)
        assert error.value.status_code == code and words in error.value.detail and KEY not in error.value.detail
    monkeypatch.setattr(m.httpx, 'post', lambda url, **k: reply(body={'choices': [{'message': {'content': '  '}}]}))
    with pytest.raises(HTTPException):
        m.complete('s', 'p', config=config)


def test_settings_file_key_is_used_until_an_admin_connects_one(monkeypatch):
    monkeypatch.setattr(m, '_stored', lambda: None)
    monkeypatch.setattr(m, 'get_settings', lambda: SimpleNamespace(openai_api_key=''))
    assert m.ai_config() is None
    monkeypatch.setattr(m, 'get_settings', lambda: SimpleNamespace(openai_api_key='legacy-key'))
    assert m.ai_config() == {'provider': 'openai', 'model': 'gpt-4', 'baseUrl': '', 'key': 'legacy-key',
                             'source': 'settings file'}
    monkeypatch.setattr(m, '_stored', lambda: {'provider': 'anthropic', 'model': 'claude-x', 'baseUrl': '', 'key': KEY})
    assert m.ai_config()['provider'] == 'anthropic' and m.ai_config()['source'] == 'admin'


def test_model_lists_drop_models_that_cannot_write(monkeypatch):
    monkeypatch.setattr(m.httpx, 'get', lambda url, **k: reply(body={'data': [
        {'id': 'gpt-b'}, {'id': 'text-embedding-3'}, {'id': 'whisper-1'}, {'id': 'gpt-a'}, {'id': 'tts-1'}]}))
    assert m.list_models('openai', KEY) == ['gpt-a', 'gpt-b']
    monkeypatch.setattr(m.httpx, 'get', lambda url, **k: reply(body={'data': [{'id': 'claude-new'}, {'id': 'claude-old'}]}))
    assert m.list_models('anthropic', KEY) == ['claude-new', 'claude-old']  # newest first, as Anthropic lists them


def _client(monkeypatch, stored=None):
    saved = {}

    class Db:
        def execute(self, sql, params=()):
            self.sql = sql
            if 'INSERT INTO "IntegrationCredential"' in sql:
                saved['params'] = params
            return self

        def fetchone(self):
            return {'n': '"IntegrationCredential"'}

    @contextmanager
    def connection():
        yield Db()
    monkeypatch.setattr(m, 'lms_connection', connection)
    monkeypatch.setattr(m, '_stored', lambda: stored)
    monkeypatch.setattr(m, 'get_settings', lambda: SimpleNamespace(openai_api_key=''))
    monkeypatch.setattr(m, 'seal', lambda value: 'sealed:' + value['key'])
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: ADMIN
    return TestClient(app), saved


def test_connect_tests_the_provider_before_saving_and_never_returns_the_key(monkeypatch):
    client, saved = _client(monkeypatch)
    monkeypatch.setattr(m.httpx, 'post', lambda url, **k: reply(401))
    body = {'provider': 'anthropic', 'model': 'claude-haiku-5-5', 'key': KEY}
    response = client.put('/api/lms/ai', json=body)
    assert response.status_code == 400 and 'rejected this key' in response.json()['detail'] and not saved

    monkeypatch.setattr(m.httpx, 'post', lambda url, **k: reply(body={'content': [{'type': 'text', 'text': 'OK'}]}))
    response = client.put('/api/lms/ai', json=body)
    assert response.status_code == 200 and response.json()['message'] == 'AI connected: Claude (Anthropic) · claude-haiku-5-5'
    sealed, settings, by = saved['params']
    assert sealed == 'sealed:' + KEY and '"provider": "anthropic"' in settings and by == 'admin-1'

    client, _ = _client(monkeypatch, stored={'provider': 'anthropic', 'model': 'claude-haiku-5-5', 'baseUrl': '', 'key': KEY})
    status = client.get('/api/lms/ai').json()
    assert status['connected'] and status['keyEnding'] == '1234' and status['providerLabel'] == 'Claude (Anthropic)'
    assert KEY not in str(status)
    # Changing only the model keeps the saved key; a new provider needs its own key.
    assert client.put('/api/lms/ai', json={'provider': 'anthropic', 'model': 'claude-other'}).status_code == 200
    response = client.put('/api/lms/ai', json={'provider': 'groq', 'model': 'llama'})
    assert response.status_code == 400 and 'Paste the API key' in response.json()['detail']


def test_only_admins_can_see_or_change_ai(monkeypatch):
    client, _ = _client(monkeypatch)
    client.app.dependency_overrides[authenticate] = lambda: Principal(subject='t', permissions=frozenset(['read:assigned-training']))
    assert client.get('/api/lms/ai').status_code == 403
    assert client.put('/api/lms/ai', json={'provider': 'openai', 'model': 'gpt', 'key': KEY}).status_code == 403
    assert client.post('/api/lms/ai/models', json={'provider': 'openai', 'key': KEY}).status_code == 403
