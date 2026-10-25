import re
from collections import OrderedDict
from threading import RLock
from time import monotonic
from typing import Annotated
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from ..auth import Principal, require_permission
from ..config import get_settings
from ..identity_admin import management_get
from .database import default_tenant, tenant_session

router = APIRouter(prefix='/api/lead-management', tags=['Lead Management identity'])
_profiles = OrderedDict()
_profile_lock = RLock()


def directory_profile(subject):
    """Coalesce profile reads for 30s; JWT/permissions and CRM active status stay live.

    Unverified-email accounts intentionally recheck the directory for verified
    email adoption. A page can request that same profile many times concurrently.
    Scope the bounded cache to the full identity environment and never cache errors.
    """
    settings = get_settings()
    key = (settings.auth0_issuer, settings.auth0_management_client_id,
           settings.auth0_db_connection_name, settings.auth0_audience, subject)
    with _profile_lock:
        cached = _profiles.get(key)
        if cached and cached[0] > monotonic():
            _profiles.move_to_end(key)
            return dict(cached[1])
        profile = management_get('users/' + quote(subject, safe=''), {})
        if profile.get('user_id') != subject:
            raise HTTPException(503, 'Identity directory returned an unexpected account')
        _profiles[key] = (monotonic() + 30, dict(profile))
        _profiles.move_to_end(key)
        while len(_profiles) > 256:
            _profiles.popitem(last=False)
        return dict(profile)

PERMISSIONS = ['users.read','users.manage','groups.read','groups.manage','leads.read','leads.write','leads.delete','leads.purge',
    'pipeline.read','pipeline.write','cases.read','cases.write','learners.read','learners.write','admin.programs.manage',
    'admin.courses.manage','admin.batches.manage','agents.read','agents.run','reports.read','leaves.read.self','leaves.read.all',
    'events.manage.self','integrations.read','integrations.manage','messaging.read','messaging.send','media.read','media.upload','media.manage']


class LeadIdentity(BaseModel):
    user_id: str
    tenant_id: str
    email: str
    name: str | None
    role: str
    active: bool

    def context(self):
        user = dict(id=self.user_id, tenantId=self.tenant_id, email=self.email, name=self.name, role=self.role, active=self.active)
        return dict(userId=self.user_id, tenantId=self.tenant_id, user=user,
                    permissions=['leads.read', 'leads.write'])


def identity(row):
    if not row['active']:
        raise HTTPException(403, 'CRM account is inactive')
    return LeadIdentity(user_id=str(row['id']), tenant_id=str(row['tenant_id']), email=row['email'], name=row['name'], role=row['role'], active=row['active'])


def provision_party(session, tenant, email, name):
    params = dict(tenant=tenant, email=email, name=name or email)
    # Shared by JIT login and advisor creation to serialize case-insensitive adoption.
    session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 7101))'), {'key': tenant + ':' + email.lower()})
    party = session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND LOWER(email)=LOWER(:email) LIMIT 1 FOR UPDATE'), params).first()
    if party:
        party_id = party.id
        session.execute(text('UPDATE party SET is_internal=true WHERE tenant_id=:tenant AND id=:id'), dict(tenant=tenant, id=party_id))
    else:
        party_id = session.execute(text("INSERT INTO party (tenant_id,kind,name,email,is_internal,identifiers,attributes) VALUES (:tenant,'person',:name,:email,true,'{}'::jsonb,'{}'::jsonb) RETURNING id"), params).scalar_one()
    session.execute(text("""INSERT INTO contact_point (tenant_id,party_id,kind,value,label,is_primary)
        VALUES (:tenant,:party,'email',:email,'primary',true)
        ON CONFLICT (tenant_id,party_id,kind) WHERE is_primary DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()"""),
        dict(tenant=tenant, party=party_id, email=email))
    return party_id


def resolve_identity(principal: Annotated[Principal, Depends(require_permission('admin:dashboards'))]):
    tenant, subject = default_tenant(), 'beta:' + principal.subject
    # Existing subjects are resolved inside the same tenant/RLS boundary as writes.
    with tenant_session(tenant) as session:
        row = session.execute(text('SELECT id,tenant_id,email,name,role,active FROM app_user WHERE tenant_id=:tenant AND auth0_sub=:subject'),
            dict(tenant=tenant, subject=subject)).mappings().first()
        if row and not row['email'].endswith('@auth0.local'):
            return identity(row)
        if row and not row['active']:
            raise HTTPException(403, 'CRM account is inactive')
    profile = directory_profile(principal.subject)
    # Browser payload fields cannot establish identity or account adoption.
    if profile.get('user_id') != principal.subject:
        raise HTTPException(503, 'Identity directory returned an unexpected account')
    email = profile.get('email') if profile.get('email_verified') is True else None
    if not isinstance(email, str) or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        email = re.sub(r'[^a-zA-Z0-9._-]', '_', subject) + '@auth0.local'
    name = profile.get('name') or profile.get('nickname') or None
    if not isinstance(name, (str, type(None))):
        name = None
    params = dict(tenant=tenant, subject=subject, email=email, name=name)
    with tenant_session(tenant) as session:
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:subject, 7100))'), params)
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 7101))'), {'key': tenant + ':' + email.lower()})
        existing = session.execute(text('SELECT * FROM app_user WHERE tenant_id=:tenant AND (auth0_sub=:subject OR LOWER(email)=LOWER(:email)) ORDER BY (auth0_sub=:subject) DESC NULLS LAST FOR UPDATE'), params).mappings().all()
        if len(existing) > 1:
            raise HTTPException(409, 'CRM identity has conflicting email records; contact an administrator')
        if existing:
            if not existing[0]['active']:
                raise HTTPException(403, 'CRM account is inactive')
            row = session.execute(text('UPDATE app_user SET auth0_sub=:subject,email=:email,name=COALESCE(:name,name) WHERE tenant_id=:tenant AND id=:id RETURNING id,tenant_id,email,name,role,active'), {**params, 'id': existing[0]['id']}).mappings().one()
        else:
            party = provision_party(session, tenant, email, name)
            row = session.execute(text("INSERT INTO app_user (tenant_id,party_id,email,name,role,active,auth0_sub) VALUES (:tenant,:party,:email,:name,'admin',true,:subject) RETURNING id,tenant_id,email,name,role,active"), {**params, 'party': party}).mappings().one()
        return identity(row)


LeadAdmin = Annotated[LeadIdentity, Depends(resolve_identity)]


@router.get('/identity')
def current_identity(user: LeadAdmin):
    return user.context()


@router.get('/health')
def health():
    with tenant_session(default_tenant()) as session:
        return {'ok': True, 'db': {'now': session.scalar(text('SELECT now()'))}}
