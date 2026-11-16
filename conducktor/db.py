"""Postgres connections and migrations."""

import logging
from importlib import resources

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

log = logging.getLogger(__name__)

# A connection whose rows are dicts, as every connection from the pool is.
# A plain generic alias, not a `type` statement: the pool instantiates it.
Conn = psycopg.Connection[DictRow]


def open_pool(url: str) -> ConnectionPool[Conn]:
    pool = ConnectionPool(url, connection_class=Conn, kwargs={"row_factory": dict_row}, open=True)
    # Fail at startup, not on the first request, if the database can't be reached.
    pool.wait(timeout=30)
    return pool


def migrate(url: str) -> list[str]:
    """Apply pending migrations in order, each in its own transaction. Returns the names applied."""
    files = sorted(
        (f for f in resources.files("conducktor.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    applied = []
    with psycopg.connect(url, autocommit=True) as conn:
        # Several processes may start at once; only one migrates.
        conn.execute("select pg_advisory_lock(hashtext('conducktor.migrate'))")
        try:
            conn.execute(
                "create table if not exists schema_migrations"
                " (name text primary key, applied_at timestamptz not null default now())"
            )
            done = {r[0] for r in conn.execute("select name from schema_migrations")}
            for f in files:
                if f.name in done:
                    continue
                with conn.transaction():
                    conn.execute(f.read_bytes())  # trusted SQL shipped with the package
                    conn.execute("insert into schema_migrations (name) values (%s)", (f.name,))
                log.info("Applied migration %s", f.name)
                applied.append(f.name)
        finally:
            conn.execute("select pg_advisory_unlock(hashtext('conducktor.migrate'))")
    return applied
