"""Sign-in API for our own accounts. The web app calls these from its server and keeps the
session token in an httpOnly cookie; browsers never see either token."""
import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import identity_local, two_step
from .auth import Principal, authenticate
from .config import get_settings


router = APIRouter(prefix='/api/auth', tags=['Sign-in'])


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=False)


class Login(Body):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128, repr=False)


class SessionToken(Body):
    sessionToken: str = Field(min_length=20, max_length=200, repr=False)


class Email(Body):
    email: str = Field(min_length=3, max_length=254)


class LinkToken(Body):
    token: str = Field(min_length=20, max_length=4000, repr=False)


class SetPassword(LinkToken):
    password: str = Field(min_length=1, max_length=128, repr=False)


class ChangePassword(Body):
    currentPassword: str = Field(min_length=1, max_length=128, repr=False)
    newPassword: str = Field(min_length=1, max_length=128, repr=False)


class Challenge(Body):
    challenge: str = Field(min_length=20, max_length=2000, repr=False)


class Code(Body):
    code: str = Field(min_length=6, max_length=20, repr=False)


class ChallengeCode(Challenge, Code):
    pass


class TurnOff(Code):
    password: str = Field(min_length=1, max_length=128, repr=False)


def visitor(request: Request) -> str:
    """The person's address, for sign-in limits. The web app's server passes it on together with
    the shared key; without that key (someone calling us directly) the request counts as the
    address it comes from, so a made-up address cannot get round the limits."""
    key = get_settings().visitor_forward_key
    given = request.headers.get('x-visitor-key', '')
    if key and given and hmac.compare_digest(given.encode(), key.encode()):
        forwarded = request.headers.get('x-visitor-ip', '').strip()
        if forwarded:
            return forwarded[:64]
    return ((request.client.host if request.client else '') or 'unknown')[:64]


def agent(request: Request) -> str:
    return request.headers.get('x-visitor-agent') or request.headers.get('user-agent') or ''


@router.post('/login')
def login(body: Login, request: Request):
    """A session, or {'twoStep': 'code' | 'setup', 'challenge'} when 2-step login comes next."""
    return identity_local.sign_in(body.email, body.password, visitor(request), agent(request))


# ---- 2-step login during sign-in (app/two_step.py) ---------------------------------------------

@router.post('/login/two-step')
def login_two_step(body: ChallengeCode, request: Request):
    return two_step.sign_in_with_code(body.challenge, body.code, visitor(request), agent(request))


@router.post('/login/two-step/setup')
def login_two_step_setup(body: Challenge, request: Request):
    return two_step.start_setup_at_sign_in(body.challenge, visitor(request))


@router.post('/login/two-step/enable')
def login_two_step_enable(body: ChallengeCode, request: Request):
    return two_step.finish_setup_at_sign_in(body.challenge, body.code, visitor(request), agent(request))


# ---- 2-step login in the account's own settings ------------------------------------------------

def _limit(principal: Principal):
    if identity_local.throttled('two-step-self:' + principal.subject, 10, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')


@router.get('/two-step')
def two_step_status(principal: Annotated[Principal, Depends(authenticate)]):
    return two_step.status(principal.subject)


@router.post('/two-step/setup')
def two_step_setup(principal: Annotated[Principal, Depends(authenticate)]):
    _limit(principal)
    return two_step.start_setup(principal.subject)


@router.post('/two-step/enable')
def two_step_enable(body: Code, principal: Annotated[Principal, Depends(authenticate)]):
    _limit(principal)
    return two_step.enable(principal.subject, principal.session, body.code)


@router.post('/two-step/backup-codes')
def two_step_backup_codes(body: Code, principal: Annotated[Principal, Depends(authenticate)]):
    _limit(principal)
    return two_step.replace_backup_codes(principal.subject, body.code)


@router.post('/two-step/disable')
def two_step_disable(body: TurnOff, principal: Annotated[Principal, Depends(authenticate)]):
    _limit(principal)
    return two_step.disable(principal.subject, body.password, body.code)


@router.post('/refresh')
def refresh(body: SessionToken):
    return identity_local.refresh_session(body.sessionToken)


@router.post('/logout', status_code=204)
def logout(body: SessionToken):
    identity_local.end_session(body.sessionToken)
    return Response(status_code=204)


@router.post('/password/forgot', status_code=202)
def forgot_password(body: Email, request: Request):
    identity_local.request_password_reset(body.email, visitor(request))
    return {'ok': True}


@router.post('/password/link-info')
def link_info(body: LinkToken, request: Request):
    if identity_local.throttled('link-ip:' + visitor(request), 30, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    return identity_local.link_details(body.token)


@router.post('/password/set')
def set_password(body: SetPassword, request: Request):
    if identity_local.throttled('set-ip:' + visitor(request), 20, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    return identity_local.set_password_from_link(body.token, body.password, visitor(request), agent(request))


@router.post('/password/change', status_code=204)
def change_password(body: ChangePassword, principal: Annotated[Principal, Depends(authenticate)]):
    if identity_local.throttled('change:' + principal.subject, 10, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    identity_local.change_password(principal.subject, principal.session, body.currentPassword, body.newPassword)
    return Response(status_code=204)


@router.post('/email/verify')
def verify_email(body: LinkToken, request: Request):
    if identity_local.throttled('verify-ip:' + visitor(request), 30, 600):
        raise HTTPException(429, 'Too many attempts. Try again in a few minutes.')
    return identity_local.verify_email_from_link(body.token)
