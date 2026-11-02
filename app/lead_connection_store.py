"""Encrypted, environment-local connection settings for the deployment's tenant."""
import json
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from sqlalchemy import text
from .config import get_settings as base_settings
from .orm import unit_of_work


def cipher():
    try:
        return Fernet(base_settings().lead_connection_encryption_key.encode())
    except (ValueError, TypeError):
        raise HTTPException(503, 'Connection storage needs an encryption key on this server') from None


def decode(value):
    try:
        return json.loads(cipher().decrypt(value.encode()))
    except (InvalidToken, ValueError):
        raise HTTPException(503, 'Saved connections cannot be read; check the server encryption key') from None


def get_settings():
    base = base_settings()
    if not base.lead_connection_encryption_key: return base
    from .lead_management.database import default_tenant
    with unit_of_work() as db:
        payload = db.scalar(text('SELECT payload FROM "LeadConnectionSettings" WHERE "tenantId"=:tenant'), {'tenant': default_tenant()})
    return base.model_copy(update=decode(payload)) if payload else base


def save_settings(tenant, values):
    from .lead_management.database import default_tenant
    if str(tenant) != str(default_tenant()): raise HTTPException(403, 'Workspace does not match this deployment')
    encryption = cipher()
    with unit_of_work() as db:
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:tenant, 7913))'), {'tenant':str(tenant)})
        old = db.scalar(text('SELECT payload FROM "LeadConnectionSettings" WHERE "tenantId"=:tenant FOR UPDATE'), {'tenant':str(tenant)})
        merged = decode(old) if old else {}
        merged.update(values)
        payload = encryption.encrypt(json.dumps(merged).encode()).decode()
        db.execute(text('''INSERT INTO "LeadConnectionSettings" ("tenantId",payload) VALUES (:tenant,:payload)
            ON CONFLICT ("tenantId") DO UPDATE SET payload=EXCLUDED.payload,"updatedAt"=now()'''),
            {'tenant':str(tenant),'payload':payload})
