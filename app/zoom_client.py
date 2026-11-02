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


def s2s_token(account: str, client_id: str, client_secret: str) -> tuple[str, int]:
    """Server-to-Server OAuth: each Zoom account brings its own app keys (no redirect, no browser)."""
    try:
        response = httpx.post('https://zoom.us/oauth/token',
            params={'grant_type': 'account_credentials', 'account_id': account},
            auth=(client_id, client_secret), timeout=15, follow_redirects=False)
        if response.status_code in (400, 401, 403):
            raise Reauthorize()
        response.raise_for_status()
        data = response.json()
        if not isinstance(data.get('access_token'), str) or not data['access_token']:
            raise Reauthorize()
        return data['access_token'], int(data.get('expires_in') or 3600)
    except Reauthorize:
        raise
    except Exception:
        raise HTTPException(503, 'Zoom token service is unavailable') from None


def account_token(account_id: str) -> str:
    """A valid access token for a connected account, refreshing it when needed."""
    token = None
    with unit_of_work() as session:
        account = session.execute(text('SELECT * FROM "ZoomAccount" WHERE id=:id FOR UPDATE'), {'id': account_id}).mappings().first()
        if not account or account['status'] != 'CONNECTED' or not account['credentials']:
            raise HTTPException(409, 'Connect this Zoom account first')
        tokens = unseal(account['credentials'])
        if not isinstance(tokens, dict):
            raise HTTPException(409, 'Reconnect this Zoom account')
        fresh = account['expiresAt'] and account['expiresAt'].replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) + timedelta(seconds=60)
        if tokens.get('type') == 's2s':
            if fresh and tokens.get('access_token'):
                token = tokens['access_token']
            else:
                try:
                    token, expires = s2s_token(account['zoomAccountId'], tokens['client_id'], tokens['client_secret'])
                    tokens['access_token'] = token
                    session.execute(text('UPDATE "ZoomAccount" SET credentials=:credentials,"expiresAt"=:expires,"updatedAt"=NOW() WHERE id=:id'),
                        {'id': account_id, 'credentials': seal(tokens), 'expires': datetime.now(timezone.utc) + timedelta(seconds=expires)})
                except Reauthorize:
                    # Keys were revoked or changed in Zoom: an admin must enter new ones.
                    session.execute(text("""UPDATE "ZoomAccount" SET status='RECONNECT_REQUIRED',"updatedAt"=NOW() WHERE id=:id"""), {'id': account_id})
                    token = None
        else:
            if not all(isinstance(tokens.get(k), str) and tokens[k] for k in ('access_token', 'refresh_token')):
                raise HTTPException(409, 'Reconnect this Zoom account')
            if not fresh:
                try:
                    tokens = request_tokens({'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']})
                    session.execute(text('UPDATE "ZoomAccount" SET credentials=:credentials, "expiresAt"=:expires, scopes=:scopes, "updatedAt"=NOW() WHERE id=:id'),
                        {'id': account_id, 'credentials': seal(tokens), 'expires': datetime.now(timezone.utc) + timedelta(seconds=tokens['expires_in']), 'scopes': tokens['scope']})
                except Reauthorize:
                    session.execute(text("""UPDATE "ZoomAccount" SET status='RECONNECT_REQUIRED', credentials=NULL, "updatedAt"=NOW() WHERE id=:id"""), {'id': account_id})
                    tokens = None
            if tokens:
                token = tokens['access_token']
    # Commit the reconnect status before returning an error.
    if not token:
        raise HTTPException(409, 'Reconnect this Zoom account')
    return token


def zoom_get(account_id, path):
    token = account_token(account_id)
    try:
        return zoom_get_with_token(path, token)
    except Reauthorize:
        # A concurrent reconnect may have saved newer credentials: do not erase them.
        raise HTTPException(409, 'Zoom rejected access. Reconnect this account') from None


def zoom_post(account_id: str, path: str, body: dict) -> dict:
    """POST to the Zoom API as a connected account (e.g. create a meeting)."""
    if not path.startswith('/') or path.startswith('//'):
        raise HTTPException(400, 'Invalid Zoom resource')
    token = account_token(account_id)
    try:
        response = httpx.post('https://api.zoom.us/v2' + path, json=body,
            headers={'Authorization': 'Bearer ' + token}, timeout=30, follow_redirects=False)
    except Exception:
        raise HTTPException(503, 'Zoom could not be reached') from None
    if response.status_code == 401:
        raise HTTPException(409, 'Zoom rejected access. Check this account in Admin -> Zoom')
    if response.status_code >= 400:
        try:
            message = response.json().get('message')
        except Exception:
            message = None
        if message and 'scope' in message.lower():
            message = 'this Zoom account app needs the "meeting:write:meeting:admin" permission to create meetings'
        raise HTTPException(400, f'Zoom: {message or response.status_code}')
    return response.json()
