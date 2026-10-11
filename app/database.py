"""SQLAlchemy Core access for aggregate/report queries.

ORM units of work and Core queries share one engine, pool, and transaction policy.
Psycopg remains the PostgreSQL driver; it no longer owns a separate pool.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


def connection_url(value: str) -> str:
    url = urlsplit(value)
    query = [(k, v) for k, v in parse_qsl(url.query) if k not in {'schema', 'connection_limit', 'pool_timeout', 'pgbouncer'}]
    return urlunsplit((url.scheme, url.netloc, url.path, urlencode(query), url.fragment))


def utc_record(row):
    if row is None:
        return None
    return {key: value.replace(tzinfo=timezone.utc)
        if isinstance(value, datetime) and value.tzinfo is None else value
        for key, value in row.items()}


class CoreResult:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        return utc_record(self.result.mappings().fetchone())

    def fetchall(self):
        return [utc_record(row) for row in self.result.mappings().fetchall()]


class CoreConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, parameters=None):
        # Existing parameterized report SQL uses the PostgreSQL driver's %s style.
        # SQLAlchemy Core executes it without string interpolation or SQL rewriting.
        if not isinstance(statement, str):
            statement = statement.as_string(self.connection.connection.driver_connection)
        return CoreResult(self.connection.exec_driver_sql(statement, parameters,
            execution_options={'no_parameters': parameters is None}))

    @contextmanager
    def transaction(self, force_rollback=False):
        transaction = self.connection.begin_nested()
        try:
            yield self
            if force_rollback:
                transaction.rollback()
            else:
                transaction.commit()
        except BaseException:
            transaction.rollback()
            raise


@contextmanager
def lms_connection():
    from .orm import engine
    with engine().begin() as connection:
        yield CoreConnection(connection)


def close_pools():
    from .orm import close_engine
    close_engine()
