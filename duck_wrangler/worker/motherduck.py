"""Talking to MotherDuck directly, as an environment's service account.

dbt does the building; this is for what has to be true before dbt connects:
the target database exists, and every attachment it names is there. The DuckDB
client is pinned to a version MotherDuck supports.
"""

import hashlib
from pathlib import Path
from typing import Any

import duckdb

from duck_wrangler import ci
from duck_wrangler.worker.errors import RunError

# What prepare_account says when it makes the target database; the worker records those made for pull requests.
CREATED = "Created the database "


def session_path(token: str) -> str:
    """The connection string for one account.

    DuckDB keeps one database instance per path in a process, and MotherDuck keeps it alive after the connection
    closes. Opening plain `md:` as a second account would hit the first account's instance and fail ("a different
    configuration than existing connections"). So each account gets its own session name, from a hash of its
    token: the same account reuses its instance, and the token itself never appears in the path.
    """
    return f"md:?session_name=duck_wrangler_{hashlib.sha256(token.encode()).hexdigest()[:16]}"


def connect(token: str, work_dir: Path) -> duckdb.DuckDBPyConnection:
    """A connection to MotherDuck as the token's account. The token goes in config, never in a string we log."""
    extensions = work_dir / "duckdb-extensions"
    extensions.mkdir(parents=True, exist_ok=True)
    try:
        return duckdb.connect(
            session_path(token),
            config={"motherduck_token": token, "extension_directory": str(extensions)},
        )
    except duckdb.Error as e:
        raise RunError(f"Couldn't connect to MotherDuck as the service account: {e}") from e


def prepare_account(
    token: str, target_database: str, attachments: list[dict[str, Any]], work_dir: Path
) -> list[str]:
    """Make sure the service account has what the run's profile names. Returns what it did, for the log.

    Creates the target database if it's missing, and attaches a share that has been shared with the
    account but not attached yet. It only ever adds; it never drops or changes a database or share.
    """
    done: list[str] = []
    with connect(token, work_dir) as conn:
        try:
            # Owned databases and shares already attached to the account both count.
            have = {r[0] for r in conn.execute("select name from md_information_schema.databases").fetchall()}
            have |= {r[0] for r in conn.execute("select database_name from duckdb_databases()").fetchall()}
            if target_database not in have:
                conn.execute(f'create database if not exists "{target_database}"')
                done.append(f"{CREATED}{target_database}")

            # A source written md:<name> needs a database or attached share by that name in this account.
            # A share URL (md:_share/...) is attached by dbt itself, through the profile.
            wanted = [
                a
                for a in attachments
                if a["source"].startswith("md:") and not a["source"].startswith("md:_share/")
            ]
            if any(a["source"][3:] not in have for a in wanted):
                shared = {
                    r[0]: r[1]
                    for r in conn.execute(
                        "select name, url from md_information_schema.shared_with_me"
                    ).fetchall()
                }
                for a in wanted:
                    name = a["source"][3:]
                    if name in have:
                        continue
                    if name not in shared:
                        raise RunError(
                            f"The service account has no database or share named {name} (attached as {a['alias']}). "
                            "Share it with the service account, or change the attachment."
                        )
                    conn.execute(f"attach '{shared[name]}' as \"{name}\"")
                    done.append(f"Attached the share {name} as {a['alias']}")
            # Names and types only, never values: so a failed read from cloud storage can be traced to a
            # missing secret. MotherDuck secrets belong to one account; a person's aren't the service account's.
            secrets = conn.execute(
                "select name, type from duckdb_secrets() where storage = 'motherduck' order by name"
            ).fetchall()
            done.append(
                "Secrets stored in MotherDuck: " + ", ".join(f"{name} ({kind})" for name, kind in secrets)
                if secrets
                else "No secrets stored in MotherDuck"
            )
        except duckdb.Error as e:
            raise RunError(f"Couldn't prepare the service account's databases: {e}") from e
    return done


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def drop_pr_schemas(token: str, database: str, number: int, work_dir: Path) -> list[str]:
    """Drop the schemas a pull request's runs made in `database`. Returns their names.

    Only schemas named for the pull request go: `ci_pr_<n>` and `ci_pr_<n>_<custom schema>`.
    """
    dropped: list[str] = []
    with connect(token, work_dir) as conn:
        try:
            rows = conn.execute(
                "select schema_name from information_schema.schemata where catalog_name = ?", [database]
            ).fetchall()
            for name in ci.owned_schemas((r[0] for r in rows), number):
                conn.execute(f"drop schema {_quote(database)}.{_quote(name)} cascade")
                dropped.append(name)
        except duckdb.Error as e:
            raise RunError(f"Couldn't drop the pull request's schemas: {e}") from e
    return dropped


def read_account(token: str, work_dir: Path, username: str | None = None) -> dict[str, Any]:
    """What the token's account owns: its databases, and its shares with their settings and grants. With its
    username, also the roles it's in.

    Grants are read with SHOW GRANTS, which says whether each grantee is a user or a role; owned_shares only
    names them. Only restricted shares have grants. Roles come from SHOW ROLES TO USER, which includes roles held
    through other roles; an account can always list its own, but None means they couldn't be read.
    """
    with connect(token, work_dir) as conn:
        try:
            databases = sorted(
                r[0] for r in conn.execute("select name from md_information_schema.databases").fetchall()
            )
            shares: list[dict[str, Any]] = [
                {
                    "name": name,
                    "database": database,
                    "access": access.lower(),
                    "visibility": visibility.lower(),
                    "update": update.lower(),
                    "grants": [],
                    # md:_share/<name>/<id>: how an account the share isn't attached to attaches it.
                    "url": url,
                }
                for name, database, access, visibility, update, url in conn.execute(
                    'select name, source_db_name, access, visibility, "update", url'
                    " from md_information_schema.owned_shares order by name"
                ).fetchall()
            ]
            for share in shares:
                if share["access"] != "restricted":
                    continue
                cursor = conn.execute(f"show grants on share {_quote(share['name'])}")
                columns = [d[0].lower() for d in cursor.description or []]
                for row in cursor.fetchall():
                    grant = dict(zip(columns, row, strict=True))
                    kind = "role" if "role" in str(grant.get("grantee_type", "")).lower() else "user"
                    share["grants"].append([kind, grant["grantee_name"]])
                share["grants"].sort()
        except duckdb.Error as e:
            raise RunError(f"Couldn't read the account's databases and shares: {e}") from e
        roles: list[str] | None = None
        if username:
            try:
                cursor = conn.execute(f"show roles to user {_quote(username)}")
                columns = [d[0].lower() for d in cursor.description or []]
                at = columns.index("role_name") if "role_name" in columns else 0
                roles = sorted({str(row[at]) for row in cursor.fetchall()})
            except duckdb.Error:
                roles = None
    return {"databases": databases, "shares": shares, "roles": roles}


def read_relations(token: str, schemas: list[list[str]], work_dir: Path) -> list[list[str]]:
    """The tables and views in each [database, schema], as [database, schema, name, "table" or "view"]."""
    out: list[list[str]] = []
    with connect(token, work_dir) as conn:
        try:
            for database, schema in schemas:
                rows = conn.execute(
                    "select table_catalog, table_schema, table_name, table_type from information_schema.tables"
                    " where lower(table_catalog) = ? and lower(table_schema) = ?",
                    [database.lower(), schema.lower()],
                ).fetchall()
                out.extend([d, s, n, "view" if str(t).upper() == "VIEW" else "table"] for d, s, n, t in rows)
        except duckdb.Error as e:
            raise RunError(f"Couldn't list the tables in the environment's databases: {e}") from e
    return out


def run_statements(token: str, statements: list[str], work_dir: Path) -> None:
    """Run a reconcile operation's SQL as the token's account."""
    with connect(token, work_dir) as conn:
        try:
            for statement in statements:
                conn.execute(statement)
        except duckdb.Error as e:
            raise RunError(str(e)) from e


def drop_pr_database(token: str, name: str, work_dir: Path) -> bool:
    """Drop a pull request's database. Returns whether it existed. The caller has checked Duck Wrangler made it."""
    with connect(token, work_dir) as conn:
        try:
            exists = conn.execute(
                "select 1 from md_information_schema.databases where name = ?", [name]
            ).fetchone()
            if exists:
                conn.execute(f"drop database {_quote(name)}")
            return exists is not None
        except duckdb.Error as e:
            raise RunError(f"Couldn't drop the database {name}: {e}") from e
