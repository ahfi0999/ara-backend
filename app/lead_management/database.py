from contextlib import contextmanager
from functools import lru_cache
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from ..config import get_settings
from ..database import connection_url


@lru_cache
def engine():
    value = get_settings().lead_management_app_database_url
    if not value:
        raise HTTPException(503, 'Lead Management database is not configured')
    database = create_engine(make_url(connection_url(value)).set(drivername='postgresql+psycopg'),
        pool_size=5, max_overflow=0, pool_timeout=10, pool_pre_ping=True,
        connect_args={'connect_timeout': 10}, hide_parameters=True)
    try:
        with database.connect() as connection:
            role = connection.execute(text('SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user')).one()
            if role.rolsuper or role.rolbypassrls:
                raise HTTPException(503, 'Lead Management requires a restricted application database role')
    except Exception:
        database.dispose()
        raise
    return database


def default_tenant():
    configured = get_settings().lead_management_tenant_id.strip()
    if configured:
        try:
            return str(UUID(configured))
        except ValueError:
            raise HTTPException(503, 'Lead Management tenant configuration is invalid') from None
    with engine().connect() as connection:
        rows = connection.execute(text('SELECT id FROM tenant LIMIT 2')).all()
    if len(rows) != 1:
        raise HTTPException(503, 'Configure the Lead Management tenant explicitly')
    return str(rows[0].id)


@contextmanager
def tenant_session(tenant_id):
    try:
        tenant = str(UUID(str(tenant_id)))
    except ValueError:
        raise HTTPException(403, 'Invalid tenant') from None
    with Session(engine(), expire_on_commit=False) as session, session.begin():
        session.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {'tenant': tenant})
        yield session


def close_engine():
    if engine.cache_info().currsize:
        engine().dispose()
        engine.cache_clear()
