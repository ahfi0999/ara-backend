"""SQLAlchemy unit of work for migrated writes; maps the existing database.

Never call create_all against the application database. Schema changes are explicit.
"""
from contextlib import contextmanager
from functools import lru_cache
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from .config import get_settings
from .database import connection_url


@lru_cache
def engine():
    value = get_settings().lms_database_url
    if not value:
        from fastapi import HTTPException
        raise HTTPException(503, 'Database is not configured')
    url = make_url(connection_url(value)).set(drivername='postgresql+psycopg')
    return create_engine(url, pool_size=5, max_overflow=0, pool_timeout=10,
        pool_pre_ping=True, connect_args={'connect_timeout': 10}, hide_parameters=True)


@contextmanager
def unit_of_work():
    with Session(engine(), expire_on_commit=False) as session, session.begin():
        yield session


def session_dependency():
    with unit_of_work() as session:
        yield session


def close_engine():
    if engine.cache_info().currsize:
        engine().dispose()
        engine.cache_clear()
