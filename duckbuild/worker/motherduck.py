"""Talking to MotherDuck directly, as an environment's service account.

dbt does the building; this is for what has to be true before dbt connects:
the target database exists, and every attachment it names is there. The DuckDB
client is pinned to a version MotherDuck supports.
"""

import hashlib
import re
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb

from duckbuild import ci, semantic
from duckbuild.worker.errors import Blocked, RunError

# What prepare_account says when it makes the target database; the worker records those made for pull requests.
CREATED = "Created the database "
# The in-memory catalog each session works in, so none depends on the account having a default database.
LOCAL = "duckbuild_local"
_attach_lock = threading.Lock()
# A Validate check reads three small tables; past this it's stopped.
CHECK_SECONDS = 30


def session_path(token: str) -> str:
    """The connection string for one account.

    DuckDB keeps one database instance per path in a process, and MotherDuck keeps it alive after the connection
    closes. Opening plain `md:` as a second account would hit the first account's instance and fail ("a different
    configuration than existing connections"). So each account gets its own session name, from a hash of its
    token: the same account reuses its instance, and the token itself never appears in the path.
    """
    return f"md:?session_name=duckbuild_{hashlib.sha256(token.encode()).hexdigest()[:16]}"


def connect(token: str, work_dir: Path) -> duckdb.DuckDBPyConnection:
    """A connection to MotherDuck as the token's account. The token goes in config, never in a string we log.

    `md:` starts in the account's default database, my_db. An account without one (dropped, or a service account
    that never had it) starts in no catalog at all, and every query fails with `Catalog "" does not exist`. So each
    session moves to an empty in-memory catalog of its own: nothing here relies on a current database, every name
    is qualified, and no MotherDuck database is ever the one in use, so any of them can be dropped.
    """
    extensions = work_dir / "duckdb-extensions"
    extensions.mkdir(parents=True, exist_ok=True)
    try:
        conn = duckdb.connect(
            session_path(token),
            config={"motherduck_token": token, "extension_directory": str(extensions)},
        )
    except duckdb.Error as e:
        raise RunError(f"Couldn't connect to MotherDuck as the connection's account: {e}") from e
    try:
        # Every connection for one account shares a DuckDB instance, and threads (runs beside each other, the flight
        # watcher) open them at once. `attach if not exists` checks and then attaches, so two on a fresh instance
        # can both see no catalog and the second fails with "already exists": take turns.
        with _attach_lock:
            conn.execute(f"attach if not exists ':memory:' as {LOCAL}")
        conn.execute(f"use {LOCAL}")
    except duckdb.Error as e:
        conn.close()
        raise RunError(f"Connected to MotherDuck, but couldn't start a session: {e}") from e
    return conn


def connect_as(
    token: str, work_dir: Path, database: str, attachments: list[dict[str, Any]]
) -> duckdb.DuckDBPyConnection:
    """A connection that sees databases under the names a run's profile gives them, as dbt does.

    Only in single attach mode does MotherDuck attach a database the account owns under another name, even one another
    of its databases has. Attachments stay with the session, so each gets one of its own.
    """
    extensions = work_dir / "duckdb-extensions"
    extensions.mkdir(parents=True, exist_ok=True)
    try:
        conn = duckdb.connect(
            f"md:{database}?attach_mode=single&session_name=duckbuild_{uuid4().hex}",
            config={"motherduck_token": token, "extension_directory": str(extensions)},
        )
    except duckdb.Error as e:
        raise RunError(f"Couldn't connect to MotherDuck as the connection's account: {e}") from e
    try:
        for a in attachments:
            source = a["source"].replace("'", "''")
            conn.execute(f"attach '{source}' as {_quote(a['alias'])} (read_only)")
    except duckdb.Error as e:
        conn.close()
        raise RunError(f"Couldn't attach {a['alias']}: {str(e).splitlines()[0][:300]}") from e
    return conn


def prepare_account(
    token: str, target_database: str, attachments: list[dict[str, Any]], work_dir: Path
) -> list[str]:
    """Make sure the service account has what the run's profile names. Returns what it did, for the log.

    Creates the target database if it's missing, and attaches a share that has been shared with the
    account but not attached yet. It only ever adds; it never drops or changes a database or share.

    An attachment with a `url` is a share Duckbuild keeps in another environment: it's attached from that URL, and
    one of the same name attached from anywhere else stops the run rather than being read, since it may be an old
    account's copy. Without one, a share by that name is attached only when exactly one is shared with the account.
    """
    done: list[str] = []
    with connect(token, work_dir) as conn:
        try:
            owned = {
                r[0] for r in conn.execute("select name from md_information_schema.databases").fetchall()
            }
            attached = {r[0] for r in conn.execute("select database_name from duckdb_databases()").fetchall()}
            if target_database not in owned | attached:
                conn.execute(f'create database if not exists "{target_database}"')
                done.append(f"{CREATED}{target_database}")

            # A source written md:<name> needs a database or attached share by that name in this account.
            # A share URL (md:_share/...) is attached by dbt itself, through the profile.
            wanted = [
                a
                for a in attachments
                if a["source"].startswith("md:")
                and not a["source"].startswith("md:_share/")
                and a["source"][3:] not in owned
            ]
            from_urls = attached_urls(conn) if any(a["source"][3:] in attached for a in wanted) else {}
            shared: dict[str, list[str]] = {}
            if any(a["source"][3:] not in attached for a in wanted):
                for name, url in conn.execute(
                    "select name, url from md_information_schema.shared_with_me order by url"
                ).fetchall():
                    shared.setdefault(name, []).append(url)
            missing, wrong = [], []
            for a in wanted:
                name, expected = a["source"][3:], a.get("url")
                if name in attached:
                    if expected and from_urls.get(name) and from_urls[name] != expected:
                        wrong.append(f"{name} is attached from {from_urls[name]}, not from {expected}")
                    continue
                offered = shared.get(name, [])
                if expected:
                    url = expected
                elif len(offered) == 1:
                    url = offered[0]
                elif offered:
                    wrong.append(
                        f"{len(offered)} shares named {name} are shared with it ({', '.join(offered)}), and"
                        " Duckbuild keeps none of them, so it can't tell which to attach"
                    )
                    continue
                else:
                    missing.append(f"{name} (attached as {a['alias']})")
                    continue
                conn.execute(f"attach {_literal(url)} as {_quote(name)}")
                done.append(f"Attached the share {name} as {a['alias']}")
            if wrong:
                raise Blocked(
                    "The MotherDuck account can't attach what this run reads: "
                    + "; ".join(wrong)
                    + ". Check MotherDuck on the project's Reconcile page, then apply its plan."
                )
            if missing:
                raise Blocked(
                    "The MotherDuck account has no database or share named "
                    + ", ".join(missing)
                    + ", and none is shared with it."
                )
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
            raise RunError(f"Couldn't prepare the MotherDuck account's databases: {e}") from e
    return done


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def attached_urls(conn: duckdb.DuckDBPyConnection) -> dict[str, str]:
    """Each attached share's URL, by the name it's attached under."""
    return {
        alias: url
        for alias, url in conn.execute(
            "select alias, fully_qualified_name from MD_ALL_DATABASES()"
            " where is_attached and type = 'MotherDuck share'"
        ).fetchall()
    }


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


def refusal(message: str) -> str:
    """MotherDuck's own reason from a failed sign-in, without the extension's wrapping around it."""
    match = re.search(r"Request failed: (.*?)(?: \(.*)?\"?\)?$", message)
    return f"MotherDuck refused the token: {match.group(1)}" if match else message


def check_account(token: str, work_dir: Path) -> dict[str, Any]:
    """Who the token signs in as, how many databases its account owns and how many shares it's been granted."""
    try:
        session = connect(token, work_dir)
    except RunError as e:
        raise RunError(refusal(str(e))) from e
    with session as conn:
        timer = threading.Timer(CHECK_SECONDS, conn.interrupt)
        timer.start()
        try:
            user = conn.execute("select current_user").fetchone()
            databases = conn.execute("select count(*) from md_information_schema.databases").fetchone()
            shares = conn.execute("select count(*) from md_information_schema.shared_with_me").fetchone()
        except duckdb.Error as e:
            raise RunError(f"Signed in, but couldn't read the account: {str(e).splitlines()[0][:300]}") from e
        finally:
            timer.cancel()
    return {
        "user": str(user[0]) if user else "",
        "databases": int(databases[0]) if databases else 0,
        "shares": int(shares[0]) if shares else 0,
    }


def read_account(token: str, work_dir: Path, username: str | None = None) -> dict[str, Any]:
    """What the token's account owns: its databases, and its shares with their settings and grants, and what it
    has attached and could attach. With its username, also the roles it's in.

    Grants are read with SHOW GRANTS, which says whether each grantee is a user or a role; owned_shares only
    names them. Only restricted shares have grants. Roles come from SHOW ROLES TO USER, which includes roles held
    through other roles; an account can always list its own, but None means they couldn't be read.
    """
    with connect(token, work_dir) as conn:
        # The statement running, so a failure says which one: MotherDuck's errors rarely do.
        statement = ""

        def run(sql: str) -> duckdb.DuckDBPyConnection:
            nonlocal statement
            statement = sql
            return conn.execute(sql)

        try:
            databases = sorted(
                r[0] for r in run("select name from md_information_schema.databases").fetchall()
            )
            # Everything the account has attached, its own databases and shares from others alike, and the
            # shares others granted it, which it can attach.
            attached = sorted(
                r[0]
                for r in run("select database_name from duckdb_databases() where not internal").fetchall()
            )
            # Each name's URLs: two accounts can share databases of one name with this one.
            shared_with_me: dict[str, list[str]] = {}
            for name, url in run(
                "select name, url from md_information_schema.shared_with_me order by url"
            ).fetchall():
                shared_with_me.setdefault(name, []).append(url)
            from_urls = attached_urls(conn)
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
                for name, database, access, visibility, update, url in run(
                    'select name, source_db_name, access, visibility, "update", url'
                    " from md_information_schema.owned_shares order by name"
                ).fetchall()
            ]
            for share in shares:
                if share["access"] != "restricted":
                    continue
                cursor = run(f"show grants on share {_quote(share['name'])}")
                columns = [d[0].lower() for d in cursor.description or []]
                for row in cursor.fetchall():
                    grant = dict(zip(columns, row, strict=True))
                    kind = "role" if "role" in str(grant.get("grantee_type", "")).lower() else "user"
                    share["grants"].append([kind, grant["grantee_name"]])
                share["grants"].sort()
        except duckdb.Error as e:
            raise RunError(
                f"Couldn't read the account's databases and shares: {e} (running: {statement})"
            ) from e
        roles: list[str] | None = None
        if username:
            try:
                cursor = conn.execute(f"show roles to user {_quote(username)}")
                columns = [d[0].lower() for d in cursor.description or []]
                at = columns.index("role_name") if "role_name" in columns else 0
                roles = sorted({str(row[at]) for row in cursor.fetchall()})
            except duckdb.Error:
                roles = None
    return {
        "databases": databases,
        "shares": shares,
        "roles": roles,
        "attached": attached,
        "attached_urls": from_urls,
        "shared_with_me": shared_with_me,
    }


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


def count_rows(token: str, relations: list[str], work_dir: Path) -> dict[str, int]:
    """How many rows each table has, by its dotted name. One that can't be counted is left out."""
    if not relations:
        return {}

    def quoted(relation: str) -> str:
        return ".".join(_quote(part) for part in relation.split(".", 2))

    counts: dict[str, int] = {}
    with connect(token, work_dir) as conn:
        try:
            sql = " union all ".join(f"select ?, count(*) from {quoted(r)}" for r in relations)
            return {name: n for name, n in conn.execute(sql, relations).fetchall()}
        except duckdb.Error:
            pass
        # One that's gone or can't be read spoils the whole query, so each of the rest is counted on its own.
        for relation in relations:
            try:
                row = conn.execute(f"select count(*) from {quoted(relation)}").fetchone()
            except duckdb.Error:
                continue
            if row:
                counts[relation] = row[0]
    return counts


def run_statements(token: str, statements: list[str], work_dir: Path) -> None:
    """Run a reconcile operation's SQL as the token's account."""
    with connect(token, work_dir) as conn:
        try:
            for statement in statements:
                conn.execute(statement)
        except duckdb.Error as e:
            raise RunError(str(e)) from e


def share_url(token: str, name: str, work_dir: Path) -> str | None:
    """The URL of a share the token's account owns, or None when it has none by that name."""
    with connect(token, work_dir) as conn:
        try:
            row = conn.execute(
                "select url from md_information_schema.owned_shares where name = ?", [name]
            ).fetchone()
        except duckdb.Error as e:
            raise RunError(f"Couldn't read the URL of share {name}: {e}") from e
    return row[0] if row else None


def drop_pr_database(token: str, name: str, work_dir: Path) -> bool:
    """Drop a pull request's database. Returns whether it existed. The caller has checked Duckbuild made it."""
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


# The semantic layer's share

PLAN_REFUSED = (
    "Filtering a share needs a MotherDuck plan with table-level security and secure views (Business or"
    " Enterprise). Set the semantic layer to share all tables, or change plan."
)


def _show_secure_views(conn: duckdb.DuckDBPyConnection, share: str) -> dict[str, list[str]]:
    """The secure views on a share that replace tables, as {schema.table: [column, …]}."""
    cursor = conn.execute(f"show secure views on share {_quote(share)}")
    names = [d[0].lower() for d in cursor.description or []]
    out: dict[str, list[str]] = {}
    for row in cursor.fetchall():
        view = dict(zip(names, row, strict=True))
        if view.get("replaces_table") in (False, "false"):
            continue
        out[f"{view['schema_name']}.{view['view_name']}".lower()] = [
            str(c) for c in view.get("columns") or []
        ]
    return out


def sync_semantic_share(
    token: str,
    share: str,
    database: str,
    pattern: list[str] | None,
    columns: dict[str, set[str] | None],
    work_dir: Path,
) -> dict[str, Any]:
    """Make the semantic layer's share hold what it should, as its owner. Returns what it found and did.

    `pattern` None shares the whole database, with no secure views. Otherwise the share holds the tables in
    `pattern`, and each table in `columns` is replaced by a secure view of only the columns named there (None for
    a table shared whole). A share that doesn't exist yet is left to reconcile, which creates it.
    Returns {"exists", "views": {table: [column]}, "changed": [sentence], "problems": [sentence]}.
    """
    result: dict[str, Any] = {"exists": False, "views": {}, "changed": [], "problems": []}
    with connect(token, work_dir) as conn:
        try:
            row = conn.execute(
                "select include_pattern from md_information_schema.owned_shares where name = ?", [share]
            ).fetchone()
            if pattern is not None:
                # Each table's columns in order, so a secure view lists them the way the table does.
                for table, wanted in sorted(columns.items()):
                    if wanted is None:
                        continue
                    schema, name = table.split(".", 1)
                    have = [
                        r[0]
                        for r in conn.execute(
                            "select column_name from information_schema.columns where lower(table_catalog) = ?"
                            " and lower(table_schema) = ? and lower(table_name) = ? order by ordinal_position",
                            [database.lower(), schema, name],
                        ).fetchall()
                    ]
                    if not have:
                        result["problems"].append(
                            f"{database}.{table} isn't built yet, so it isn't in the share."
                        )
                        continue
                    keep = [c for c in have if c.lower() in wanted]
                    if len(keep) < len(have):
                        result["views"][table] = keep
            if row is None:
                return result
            result["exists"] = True
            current_pattern = sorted(p.lower() for p in row[0]) if row[0] else None
            current_views = _show_secure_views(conn, share)
            if pattern is None:
                if current_views:
                    conn.execute(
                        f"alter share {_quote(share)} "
                        + ", ".join(f"drop secure view {_dotted(t)}" for t in sorted(current_views))
                    )
                    result["changed"].append("Removed the secure views, so every column is shared")
                if current_pattern is not None:
                    conn.execute(f"alter share {_quote(share)} reset include_pattern")
                    result["changed"].append("Shared every table again")
                return result
            if current_pattern != sorted(pattern):
                conn.execute(
                    f"alter share {_quote(share)} set include_pattern {semantic.pattern_sql(pattern)}"
                )
                result["changed"].append(f"Shared only {', '.join(pattern)}")
            actions = [
                "add or replace " + semantic.secure_view_sql(t, cols)
                for t, cols in sorted(result["views"].items())
                if [c.lower() for c in current_views.get(t, [])] != [c.lower() for c in cols]
            ]
            actions += [
                f"drop secure view {_dotted(t)}" for t in sorted(set(current_views) - set(result["views"]))
            ]
            if actions:
                # One statement, so they apply together.
                conn.execute(f"alter share {_quote(share)} " + ", ".join(actions))
                result["changed"].append(
                    "Shared only the columns the semantic models read from "
                    + (", ".join(sorted(result["views"])) or "no table")
                )
        except duckdb.Error as e:
            if "not enabled for this account" in str(e).lower():
                result["problems"].append(PLAN_REFUSED)
            else:
                raise RunError(f"Couldn't update the semantic layer's share: {e}") from e
    return result


def _dotted(table: str) -> str:
    return ".".join(_quote(p) for p in table.split(".", 1))


def attach_share(token: str, alias: str, share: str, url: str | None, work_dir: Path) -> str | None:
    """Attach a share to the token's account under `alias`, if it isn't already. Returns a problem, or None."""
    with connect(token, work_dir) as conn:
        try:
            if alias in {
                r[0] for r in conn.execute("select name from md_information_schema.databases").fetchall()
            }:
                return (
                    f"The connection's account has a database of its own named {alias}, so the share can't be"
                    " attached under that name. Choose another connection."
                )
            if alias in {
                r[0] for r in conn.execute("select database_name from duckdb_databases()").fetchall()
            }:
                was = attached_urls(conn).get(alias)
                if url and was and was != url:
                    return (
                        f"{alias} is attached from {was}, not from the share {share}. Check MotherDuck on the"
                        " project's Reconcile page, then apply its plan."
                    )
                return None
            if not url:
                shared = conn.execute(
                    "select url from md_information_schema.shared_with_me where name = ?", [share]
                ).fetchone()
                url = shared[0] if shared else None
            if not url:
                return (
                    f"The share {share} hasn't been granted to the connection's account yet. Apply the project's"
                    " reconcile plan to create and grant it."
                )
            conn.execute(f"attach '{url}' as {_quote(alias)}")
        except duckdb.Error as e:
            return f"Couldn't attach the share {share} as {alias}: {e}"
    return None
