"""The connection to the local PostgreSQL database, from the settings in .env.

The API always needs the database, so its modules import `get_connection` at the top.
Pipeline commands import `engine` inside the function that opens the connection, for two
reasons: commands that work without a database (audits and reviews of cached SEC files)
then run without any settings, and tests can replace `engine` for the duration of a test.
The API modules that some commands call (the screener, the backtest, the app for the
static export) import this module, so those commands import them inside the function too.
Tables and queries need only the models (app/models), which import nothing from here.
"""

from collections.abc import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection

from app.core.config import settings

database_url = URL.create(
    drivername="postgresql+psycopg",
    username=settings.postgres_user,
    password=settings.postgres_password,
    host=settings.postgres_host,
    port=settings.postgres_port,
    database=settings.postgres_db,
)


def create_database_engine(url: URL):
    """An engine whose pool checks each connection before handing it out.

    After PostgreSQL restarts, every pooled connection is dead; without the check, the
    first request on each of them would fail with 503 (N3, measured 11.11.2026).
    """
    return create_engine(url, connect_args={"connect_timeout": 5}, pool_pre_ping=True)


engine = create_database_engine(database_url)


def get_connection() -> Iterator[Connection]:
    """Keep one database connection open for the duration of an HTTP request."""
    with engine.connect() as connection:
        yield connection


def lock_data_imports(connection: Connection) -> None:
    """Serialize imports and rebuilds with one transaction-scoped advisory lock."""
    connection.execute(text("SELECT pg_advisory_xact_lock(204812, 1)"))
