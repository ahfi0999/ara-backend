from functools import lru_cache
from typing import Annotated
from urllib.parse import urlparse
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from .config import get_settings

bearer = HTTPBearer(auto_error=False)
ALIASES = {
    'read:courses': 'read:training-programs',
    'read:mycourses': 'read:my-training',
    'create:courses': 'create:training-programs',
    'update:courses': 'update:training-programs',
}


class Principal(BaseModel):
    subject: str
    permissions: frozenset[str]


@lru_cache
def jwks_client(issuer: str):
    return jwt.PyJWKClient(issuer.rstrip('/') + '/.well-known/jwks.json', timeout=10)


def authenticate(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
    if credentials is None:
        raise HTTPException(401, 'Authentication required', headers={'WWW-Authenticate': 'Bearer'})
    settings = get_settings()
    issuer = settings.auth0_issuer.rstrip('/') + '/'
    if urlparse(issuer).scheme != 'https' or not settings.auth0_audience:
        raise HTTPException(503, 'Authentication is not configured')
    try:
        key = jwks_client(issuer).get_signing_key_from_jwt(credentials.credentials)
        claims = jwt.decode(
            credentials.credentials, key.key, algorithms=['RS256'],
            audience=settings.auth0_audience, issuer=issuer,
            # Auth0 can issue a token slightly ahead of this server's clock.
            # Keep validation enabled, allowing only a small clock difference.
            leeway=5,
            options={'require': ['exp', 'iat', 'sub', 'iss', 'aud']},
        )
        if not isinstance(claims.get('sub'), str) or not claims['sub']:
            raise jwt.InvalidTokenError('Missing subject')
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(503, 'Identity provider temporarily unavailable') from None
    except jwt.PyJWTError:
        raise HTTPException(401, 'Invalid or expired access token', headers={'WWW-Authenticate': 'Bearer'}) from None
    raw = claims.get('permissions', [])
    permissions = frozenset(ALIASES.get(p, p) for p in raw if isinstance(p, str)) if isinstance(raw, list) else frozenset()
    return Principal(subject=claims['sub'], permissions=permissions)


def require_permission(permission: str):
    def check(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
        if permission not in principal.permissions and 'admin:dashboards' not in principal.permissions:
            raise HTTPException(403, 'Insufficient permissions')
        return principal
    return check
