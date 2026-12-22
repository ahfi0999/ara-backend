"""Admin -> Setup -> AI: the AI provider the LMS uses (topic name suggestions and Fiona AI).

Any provider can be used. Claude (Anthropic) has its own API; GPT (OpenAI), Groq and most others
share the OpenAI request style, so "Other" only needs the provider's API address. The key is stored
sealed in "IntegrationCredential" (provider 'ai') and is never sent back to the browser. Until an
admin connects one, the OpenAI key from the backend settings file is used, as before.
Prompts and answers are never logged.
"""
import ipaddress
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from .auth import Principal, require_permission
from .config import get_settings
from .database import lms_connection
from .zoom_security import seal, unseal

router = APIRouter(prefix='/api/lms/ai', tags=['AI'])
Admin = Annotated[Principal, Depends(require_permission('admin:dashboards'))]
Provider = Literal['anthropic', 'openai', 'groq', 'other']

PROVIDERS = {
    'anthropic': {'label': 'Claude (Anthropic)', 'base': 'https://api.anthropic.com/v1',
                  'keysUrl': 'https://console.anthropic.com/settings/keys'},
    'openai': {'label': 'GPT (OpenAI)', 'base': 'https://api.openai.com/v1', 'keysUrl': 'https://platform.openai.com/api-keys'},
    'groq': {'label': 'Groq', 'base': 'https://api.groq.com/openai/v1', 'keysUrl': 'https://console.groq.com/keys'},
    'other': {'label': 'Other (OpenAI-compatible)', 'base': '', 'keysUrl': ''},
}
LEGACY_MODEL = 'gpt-4'  # the model the settings-file OpenAI key has always used for Fiona AI
# Model names that only embed, transcribe, speak, draw or moderate: they cannot write a topic name.
NOT_TEXT = ('embed', 'whisper', 'tts', 'dall-e', 'moderation', 'davinci', 'babbage', 'transcri', 'audio',
            'realtime', 'image', 'guard', 'search', 'sora', 'speech')


def _stored() -> dict | None:
    try:
        with lms_connection() as db:
            if not db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n']:
                return None
            row = db.execute('SELECT credentials,settings FROM "IntegrationCredential" WHERE provider=%s', ('ai',)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    settings = row['settings'] or {}
    return {'provider': settings.get('provider', ''), 'model': settings.get('model', ''),
            'baseUrl': settings.get('baseUrl', ''), 'key': unseal(row['credentials']).get('key', '')}


def ai_config() -> dict | None:
    """The provider, model and key to use: Admin -> Setup -> AI first, else the settings-file OpenAI key."""
    stored = _stored()
    if stored and stored['key'] and stored['provider'] in PROVIDERS and stored['model']:
        return {**stored, 'source': 'admin'}
    key = get_settings().openai_api_key.strip()
    if key:
        return {'provider': 'openai', 'model': LEGACY_MODEL, 'baseUrl': '', 'key': key, 'source': 'settings file'}
    return None


def _base(provider: str, base_url: str | None) -> str:
    base = (PROVIDERS[provider]['base'] or base_url or '').strip().rstrip('/')
    parts = urlsplit(base)
    host = (parts.hostname or '').lower()
    try:
        literal = bool(ipaddress.ip_address(host))
    except ValueError:
        literal = False
    if parts.scheme != 'https' or not host or '.' not in host or literal or host.endswith(('.local', '.internal')):
        raise HTTPException(400, "Enter the provider's API address, e.g. https://api.example.com/v1")
    return base


def _headers(provider: str, key: str) -> dict:
    if provider == 'anthropic':
        return {'x-api-key': key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'}
    return {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}


def _problem(response: httpx.Response) -> HTTPException:
    """Say what went wrong in words an admin can act on, without echoing the request."""
    code = response.status_code
    if code in (401, 403):
        return HTTPException(400, 'The AI provider rejected this key. Check it was copied in full.')
    if code == 404:
        return HTTPException(400, 'The AI provider does not offer this model to this key. Pick another model.')
    if code == 429:
        return HTTPException(429, 'The AI provider is busy, or this key has run out of credit. Try again later.')
    try:
        error = response.json().get('error')
        message = error.get('message') if isinstance(error, dict) else error
    except Exception:
        message = None
    if code == 400 and isinstance(message, str) and message.strip():
        return HTTPException(400, 'The AI provider said: ' + ' '.join(message.split())[:200])
    return HTTPException(502, f'The AI provider could not answer right now ({code}). Try again later.')


def complete(system: str, prompt: str, *, config: dict | None = None, max_tokens: int = 600,
             timeout: float = 40, user: str | None = None) -> str:
    """One question, one text answer, from whichever provider is set up."""
    config = config or ai_config()
    if not config:
        raise HTTPException(503, 'AI is not set up. An admin can connect it in Setup → AI.')
    provider = config['provider']
    base, headers = _base(provider, config.get('baseUrl')), _headers(provider, config['key'])
    if provider == 'anthropic':
        url = base + '/messages'
        body = {'model': config['model'], 'max_tokens': max_tokens, 'system': system,
                'messages': [{'role': 'user', 'content': prompt}]}
        if user:
            body['metadata'] = {'user_id': user}
    else:
        # Only the fields every OpenAI-style provider accepts, so any model on any of them works.
        url = base + '/chat/completions'
        body = {'model': config['model'], 'messages': [{'role': 'system', 'content': system},
                                                       {'role': 'user', 'content': prompt}]}
        if user and provider == 'openai':
            body['user'] = user
    try:
        response = httpx.post(url, headers=headers, json=body, timeout=timeout, follow_redirects=False)
    except httpx.HTTPError:
        raise HTTPException(503, 'The AI provider could not be reached. Try again later.') from None
    if response.status_code >= 400:
        raise _problem(response)
    try:
        data = response.json()
        if provider == 'anthropic':
            text = ''.join(block.get('text', '') for block in data.get('content', []) if block.get('type') == 'text')
        else:
            text = data['choices'][0]['message']['content'] or ''
    except Exception:
        raise HTTPException(502, 'The AI provider sent an answer that could not be read.') from None
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(502, 'The AI provider sent an empty answer.')
    return text.strip()


def list_models(provider: str, key: str, base_url: str | None = None) -> list[str]:
    """The models this key can use (checking the key costs nothing)."""
    base = _base(provider, base_url)
    try:
        response = httpx.get(base + '/models', headers=_headers(provider, key), timeout=20, follow_redirects=False,
                             params={'limit': 100} if provider == 'anthropic' else None)
    except httpx.HTTPError:
        raise HTTPException(503, 'The AI provider could not be reached. Try again later.') from None
    if response.status_code >= 400:
        raise _problem(response)
    try:
        ids = [m['id'] for m in response.json().get('data', []) if isinstance(m, dict) and isinstance(m.get('id'), str)]
    except Exception:
        raise HTTPException(502, 'The AI provider sent a model list that could not be read.') from None
    if provider == 'anthropic':
        return list(dict.fromkeys(ids))  # Anthropic lists the newest first
    return sorted({i for i in ids if not any(word in i.lower() for word in NOT_TEXT)})


# ---------------------------------------------------------------- Admin -> Setup -> AI

def _ending(key: str) -> str:
    return key[-4:] if len(key) >= 12 else ''


@router.get('')
def status(principal: Admin):
    config = ai_config()
    with lms_connection() as db:
        editable = bool(db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n'])
    providers = [{'id': key, 'label': value['label'], 'keysUrl': value['keysUrl'], 'needsAddress': not value['base']}
                 for key, value in PROVIDERS.items()]
    if not config:
        return {'connected': False, 'editable': editable, 'providers': providers}
    return {'connected': True, 'editable': editable, 'providers': providers, 'source': config['source'],
            'provider': config['provider'], 'providerLabel': PROVIDERS[config['provider']]['label'],
            'model': config['model'], 'baseUrl': config.get('baseUrl') or '', 'keyEnding': _ending(config['key'])}


class ModelsInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    provider: Provider
    key: str | None = Field(default=None, min_length=10, max_length=400, repr=False)
    baseUrl: str | None = Field(default=None, max_length=200)


class AIInput(ModelsInput):
    model: str = Field(min_length=1, max_length=120, pattern=r'^[\w.:/@+-]+$')


def _key_for(body: ModelsInput) -> str:
    """The pasted key, or the saved one when only the model (or nothing) is being changed."""
    if body.key:
        return body.key
    stored = _stored()
    if stored and stored['key'] and stored['provider'] == body.provider:
        return stored['key']
    raise HTTPException(400, 'Paste the API key for this provider')


@router.post('/models')
def models(body: ModelsInput, principal: Admin):
    found = list_models(body.provider, _key_for(body), body.baseUrl)
    if not found:
        raise HTTPException(400, 'This key has no models that can write text')
    return {'models': found}


@router.put('')
def connect(body: AIInput, principal: Admin):
    """Connect (or switch) the AI provider. It must answer a one-word test before it is saved."""
    key = _key_for(body)
    base = _base(body.provider, body.baseUrl) if body.provider == 'other' else ''
    config = {'provider': body.provider, 'model': body.model, 'baseUrl': base, 'key': key}
    complete('Reply with the single word OK.', 'Say OK.', config=config, max_tokens=10, timeout=30)
    with lms_connection() as db:
        if not db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n']:
            raise HTTPException(409, 'AI settings storage has not been enabled for this environment')
        db.execute('''INSERT INTO "IntegrationCredential" (provider,credentials,settings,"updatedBy","updatedAt")
            VALUES ('ai',%s,%s::jsonb,%s,now())
            ON CONFLICT (provider) DO UPDATE SET credentials=EXCLUDED.credentials,settings=EXCLUDED.settings,
              "updatedBy"=EXCLUDED."updatedBy","updatedAt"=now()''',
            (seal({'key': key}), json.dumps({'provider': body.provider, 'model': body.model, 'baseUrl': base}),
             principal.subject))
    return {'message': f"AI connected: {PROVIDERS[body.provider]['label']} · {body.model}"}


@router.post('/test')
def test(principal: Admin):
    """Ask the saved provider for a one-word answer."""
    complete('Reply with the single word OK.', 'Say OK.', max_tokens=10, timeout=30)
    return {'message': 'The AI provider answered. Everything works.'}


@router.delete('')
def disconnect(principal: Admin):
    with lms_connection() as db:
        if db.execute('SELECT to_regclass(\'"IntegrationCredential"\') AS n').fetchone()['n']:
            db.execute('DELETE FROM "IntegrationCredential" WHERE provider=%s', ('ai',))
    return {'message': 'AI disconnected'}
