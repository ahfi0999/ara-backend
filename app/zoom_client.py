from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import text
from .config import get_settings
from .orm import unit_of_work
from .zoom_security import encryption_key, seal, unseal


class Tokens(BaseModel):
    model_config = ConfigDict(extra='ignore')
    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)
    expires_in: int = Field(gt=0)
    scope: str


class Reauthorize(Exception):
    pass


def zoom_config():
    config = get_settings()
    parsed = urlparse(config.zoom_redirect_uri)
    if not config.zoom_client_id or not config.zoom_client_secret or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise HTTPException(503, 'Configure the Zoom app with an HTTPS callback before connecting accounts')
    encryption_key()
    return config


def request_tokens(params):
    config = zoom_config()
    try:
        response = httpx.post('https://zoom.us/oauth/token', data=params,
            auth=(config.zoom_client_id, config.zoom_client_secret), timeout=15, follow_redirects=False)
        if response.status_code in (400, 401):
            raise Reauthorize()
        response.raise_for_status()
        return Tokens.model_validate(response.json()).model_dump()
    except Reauthorize:
        raise
    except Exception:
        raise HTTPException(503, 'Zoom token service is unavailable') from None


def zoom_get_with_token(path, token):
    if not path.startswith('/') or path.startswith('//'):
        raise HTTPException(400, 'Invalid Zoom resource')
    try:
        response = httpx.get('https://api.zoom.us/v2' + path,
            headers={'Authorization': 'Bearer ' + token}, timeout=15, follow_redirects=False)
        if response.status_code == 401:
            raise Reauthorize()
        response.raise_for_status()
        return response.json()
    except Reauthorize:
        raise
    except Exception:
        raise HTTPException(503, 'Unable to read Zoom resource; check account, scopes and meeting ID') from None


def zoom_get(account_id, path):
    token = None
    with unit_of_work() as session:
        account = session.execute(text('SELECT * FROM "ZoomAccount" WHERE id=:id FOR UPDATE'), {'id': account_id}).mappings().first()
        if not account or account['status'] != 'CONNECTED' or not account['credentials']:
            raise HTTPException(409, 'Connect this Zoom account first')
        tokens = unseal(account['credentials'])
        if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens[k] for k in ('access_token', 'refresh_token')):
            raise HTTPException(409, 'Reconnect this Zoom account')
        if account['expiresAt'].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc) + timedelta(seconds=60):
            try:
                tokens = request_tokens({'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']})
                session.execute(text('UPDATE "ZoomAccount" SET credentials=:credentials, "expiresAt"=:expires, scopes=:scopes, "updatedAt"=NOW() WHERE id=:id'),
                    {'id': account_id, 'credentials': seal(tokens), 'expires': datetime.now(timezone.utc) + timedelta(seconds=tokens['expires_in']), 'scopes': tokens['scope']})
            except Reauthorize:
                session.execute(text('UPDATE "ZoomAccount" SET status=\'RECONNECT_REQUIRED\', credentials=NULL, "updatedAt"=NOW() WHERE id=:id'), {'id': account_id})
                tokens = None
        if tokens:
            token = tokens['access_token']
    # Commit the reconnect status before returning an error.
    if not token:
        raise HTTPException(409, 'Reconnect this Zoom account')
    try:
        return zoom_get_with_token(path, token)
    except Reauthorize:
        # A concurrent reconnect may have saved newer credentials: do not erase them.
        raise HTTPException(409, 'Zoom rejected access. Reconnect this account') from None
