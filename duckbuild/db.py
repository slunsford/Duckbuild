"""Postgres connections and migrations."""

import logging
import re
from importlib import resources
from typing import Any

import psycopg
from psycopg.rows import DictRow, dict_row, tuple_row
from psycopg_pool import ConnectionPool

log = logging.getLogger(__name__)

# A connection whose rows are dicts, as every connection from the pool is.
# A plain generic alias, not a `type` statement: the pool instantiates it.
Conn = psycopg.Connection[DictRow]


MIN_CONNECTIONS = 4
MAX_CONNECTIONS = 20


def open_pool(url: str) -> ConnectionPool[Conn]:
    # psycopg_pool's default is 4 connections, which a few slow requests at once can hold. Sized for the web app's
    # threads and the API's concurrent calls, well under Postgres's default of 100.
    pool = ConnectionPool(
        url,
        connection_class=Conn,
        kwargs={"row_factory": dict_row},
        min_size=MIN_CONNECTIONS,
        max_size=MAX_CONNECTIONS,
        open=True,
    )
    # Fail at startup, not on the first request, if the database can't be reached.
    pool.wait(timeout=30)
    return pool


# All a file holds once its migration has been renamed. It keeps the old name in the image, since the updater won't
# install one that lacks a migration the database has run (bin/check-migrations).
RENAMED = re.compile(r"\s*-- Renamed to (\S+\.sql)\s*")


def _sql_files():
    return sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )


def _renamed() -> dict[str, str]:
    """Migrations that were renamed after they were published: the old name, and the new one."""
    return {f.name: m.group(1) for f in _sql_files() if (m := RENAMED.fullmatch(f.read_text()))}


def _migration_files():
    renamed = _renamed()
    return [f for f in _sql_files() if f.name not in renamed]


class SchemaChanged(RuntimeError):
    """The database has migrations this process's code doesn't know: a newer version migrated it."""


def check_schema(conn: psycopg.Connection[Any]) -> None:
    """Stop a long-running process whose code is older than the database, with a clear message.

    Without this, a worker started before an upgrade fails on every loop with confusing SQL errors.
    """
    known = {f.name for f in _sql_files()}
    with conn.cursor(row_factory=tuple_row) as cur:
        names = [r[0] for r in cur.execute("select name from schema_migrations").fetchall()]
    unknown = [name for name in names if name not in known]
    if unknown:
        raise SchemaChanged(
            f"The database has migrations this code doesn't know ({', '.join(sorted(unknown))}). "
            "A newer version of Duckbuild migrated it; restart this process on that version."
        )


def migrate(url: str) -> list[str]:
    """Apply pending migrations in order, each in its own transaction. Returns the names applied."""
    files = _migration_files()
    applied = []
    with psycopg.connect(url, autocommit=True) as conn:
        # Several processes may start at once; only one migrates.
        conn.execute("select pg_advisory_lock(hashtext('duckbuild.migrate'))")
        try:
            conn.execute(
                "create table if not exists schema_migrations"
                " (name text primary key, applied_at timestamptz not null default now())"
            )
            done = {r[0] for r in conn.execute("select name from schema_migrations")}
            for old, new in _renamed().items():
                if old not in done:
                    continue
                # It ran under its old name, so it has run.
                with conn.transaction():
                    conn.execute(
                        "insert into schema_migrations (name, applied_at)"
                        " select %s, applied_at from schema_migrations where name = %s on conflict do nothing",
                        (new, old),
                    )
                    conn.execute("delete from schema_migrations where name = %s", (old,))
                done.add(new)
            for f in files:
                if f.name in done:
                    continue
                with conn.transaction():
                    conn.execute(f.read_bytes())  # trusted SQL shipped with the package
                    conn.execute("insert into schema_migrations (name) values (%s)", (f.name,))
                log.info("Applied migration %s", f.name)
                applied.append(f.name)
        finally:
            conn.execute("select pg_advisory_unlock(hashtext('duckbuild.migrate'))")
    return applied
