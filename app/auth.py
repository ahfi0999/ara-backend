from typing import Annotated
import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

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
    session: str | None = None  # the sign-in session this access token belongs to


def authenticate(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
    """The API is called with the short-lived access token our own sign-in issues (app/identity_local.py)."""
    if credentials is None:
        raise HTTPException(401, 'Authentication required', headers={'WWW-Authenticate': 'Bearer'})
    from .identity_local import verify_access_token
    try:
        claims = verify_access_token(credentials.credentials)
    except jwt.PyJWTError:
        raise HTTPException(401, 'Invalid or expired access token', headers={'WWW-Authenticate': 'Bearer'}) from None
    raw = claims.get('permissions', [])
    permissions = frozenset(ALIASES.get(p, p) for p in raw if isinstance(p, str)) if isinstance(raw, list) else frozenset()
    return Principal(subject=claims['sub'], permissions=permissions, session=claims['sid'])


def require_permission(permission: str):
    def check(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
        if permission not in principal.permissions and 'admin:dashboards' not in principal.permissions:
            raise HTTPException(403, 'Insufficient permissions')
        return principal
    return check
