"""Database URL resolution and process-wide SQLAlchemy engine pool."""
from collections.abc import Iterator
from contextlib import contextmanager
import os
import socket

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool

DATABASE_URL_ENV = "INCIDENT_AGENT_DATABASE_URL"
REQUIRED_DRIVER = "mysql+pymysql"

_engines: dict[str, Engine] = {}


def database_url():
    """Return the explicitly configured MySQL URL; never fall back to a file DB."""
    value = os.environ.get(DATABASE_URL_ENV, "").strip()
    if not value:
        raise RuntimeError("database_url_not_configured")
    try:
        url = make_url(value)
    except ArgumentError:
        raise RuntimeError("database_url_invalid") from None
    if url.drivername != REQUIRED_DRIVER or not url.database:
        raise RuntimeError("mysql_pymysql_database_url_required")
    return value


def database_socket_addresses(url):
    """Resolve the configured MySQL endpoint before offline I/O guards run."""
    target = make_url(url)
    host = target.host or "127.0.0.1"
    port = target.port or 3306
    addresses = {(host, port)}
    addresses.update(
        (address[0], address[1])
        for _, _, _, _, address in socket.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
        )
    )
    return frozenset(addresses)


def get_engine(url=None, *, pooled=True):
    """Reuse the process pool by default, or close connections after each use."""
    resolved = url or database_url()
    connection_options = {
        "isolation_level": "READ COMMITTED",
        "connect_args": {"init_command": "SET time_zone='+00:00'"},
    }
    if not pooled:
        return create_engine(resolved, poolclass=NullPool, **connection_options)
    engine = _engines.get(resolved)
    if engine is None:
        engine = create_engine(
            resolved,
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_size=5,
            max_overflow=5,
            pool_timeout=30,
            **connection_options,
        )
        _engines[resolved] = engine
    return engine


@contextmanager
def read_snapshot(connection: Connection) -> Iterator[Connection]:
    """Use read-only repeatable read for one transaction on a shared connection."""
    with connection.begin():
        try:
            connection.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            # Consume the options even if the caller issues no SELECT.
            connection.exec_driver_sql("START TRANSACTION")
        except SQLAlchemyError:
            # A failed START could leave next-transaction options on the connection.
            connection.invalidate()
            raise
        yield connection


def dispose_engines():
    """Close pooled connections, for CLI shutdown and isolated tests."""
    for engine in _engines.values():
        engine.dispose()
    _engines.clear()
