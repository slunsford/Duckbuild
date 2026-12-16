"""The semantic layer, from the app's side: what a project serves, the share it reads through, and calling the service.

A project has no semantic layer until an admin turns it on by choosing two things on the project's settings:

- the environment it serves, usually production. Its metrics come from the semantic manifest of that
  environment's latest successful build, so they always match what's in its database.
- the connection queries run as. The environment's own reads its database directly. Another one reads through a
  share Duckbuild keeps of that database (`<database>_semantic`), which reconcile grants to the connection's
  account and the worker attaches there under the database's name, so MetricFlow's SQL reads the same names. That
  share can hold every table, or only those the semantic models and time spines read: the worker sets its include
  pattern after each build, since the share exists only for the semantic layer and narrowing it drops nothing.

Either way, queries run with a read-scaling token the worker mints from the connection's own token and seals to a key
only the semantic service holds. The MetricFlow service is on the internal network only: the API checks a token and
its query scope, then passes the call on with the run whose manifest to use and that token, still sealed.

Turning it off, or switching connection, marks the kept share removed, so its drop waits for a person like any other.
"""

import base64
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import sqlglot
import sqlglot.errors

from duckbuild import audit
from duckbuild.db import Conn
from duckbuild.settings import Settings

# A query can wait on MotherDuck waking a read replica, which the first time can take a minute or more.
TIMEOUT = 180
TABLES = {"semantic_models": "Only the semantic models' tables", "all": "All tables"}
SHARE_SUFFIX = "_semantic"


class SemanticError(Exception):
    """The service's answer when it can't do something: a kind the API maps to a status, and a sentence."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


# Settings


def settings_for(conn: Conn, project_id: int) -> dict[str, Any]:
    """A project's semantic layer settings, with the names of what they point at."""
    row = conn.execute(
        "select p.id, p.slug, p.semantic_environment_id, p.semantic_connection_id, p.semantic_tables,"
        " e.name as environment_name, e.slug as environment_slug, e.target_database, e.for_viewers,"
        " e.connection_id as environment_connection_id,"
        " c.name as connection_name, c.username, c.token_secret_id is not null as connection_has_token"
        " from projects p left join environments e on e.id = p.semantic_environment_id"
        " left join connections c on c.id = p.semantic_connection_id where p.id = %s",
        (project_id,),
    ).fetchone()
    assert row is not None
    row["on"] = row["semantic_environment_id"] is not None and row["semantic_connection_id"] is not None
    row["through_share"] = row["on"] and row["semantic_connection_id"] != row["environment_connection_id"]
    return row


def environment_choices(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """The environments a project's semantic layer can serve: active ones that build with dbt."""
    return conn.execute(
        "select id, slug, name, connection_id, production from environments where project_id = %s"
        " and target_database is not null and active order by production desc, lower(name)",
        (project_id,),
    ).fetchall()


def connection_choices(conn: Conn) -> list[dict[str, Any]]:
    return conn.execute(
        "select id, name, username, organization from connections order by lower(name)"
    ).fetchall()


def validate(conn: Conn, project_id: int, form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """The semantic layer part of a project's form. No environment turns it off."""
    raw_env, raw_conn = form.get("semantic_environment_id") or "", form.get("semantic_connection_id") or ""
    values: dict[str, Any] = {
        "semantic_environment_id": int(raw_env) if raw_env.isdigit() else None,
        "semantic_connection_id": int(raw_conn) if raw_conn.isdigit() else None,
        "semantic_tables": form.get("semantic_tables") or "semantic_models",
    }
    errs: dict[str, str] = {}
    if values["semantic_environment_id"] is None:
        values["semantic_connection_id"] = None
        return values, errs
    if values["semantic_environment_id"] not in {e["id"] for e in environment_choices(conn, project_id)}:
        errs["semantic_environment_id"] = (
            "Choose one of this project's environments that build with dbt, or none."
        )
    if values["semantic_connection_id"] not in {c["id"] for c in connection_choices(conn)}:
        errs["semantic_connection_id"] = "Choose the connection queries run as."
    if values["semantic_tables"] not in TABLES:
        errs["semantic_tables"] = "Choose which tables the share holds."
    return values, errs


def save(conn: Conn, project: dict[str, Any], values: dict[str, Any], actor_id: int) -> None:
    """Store a project's semantic layer settings and keep, or let go of, its share."""
    before = settings_for(conn, project["id"])
    conn.execute(
        "update projects set semantic_environment_id = %s, semantic_connection_id = %s, semantic_tables = %s"
        " where id = %s",
        (
            values["semantic_environment_id"],
            values["semantic_connection_id"],
            values["semantic_tables"],
            project["id"],
        ),
    )
    after = settings_for(conn, project["id"])
    ensure_share(conn, project["id"])
    changed = {
        label: {"from": before[key], "to": after[key]}
        for label, key in (
            ("environment", "environment_name"),
            ("connection", "connection_name"),
            ("tables", "semantic_tables"),
        )
        if before[key] != after[key]
    }
    if changed:
        audit.record(conn, actor_id, "project.semantic_layer", "project", project["slug"], changed)


def share_name(database: str) -> str:
    return database[: 63 - len(SHARE_SUFFIX)] + SHARE_SUFFIX


def ensure_share(conn: Conn, project_id: int) -> None:
    """Keep the share a semantic layer reads through, when it reads as another connection; otherwise let it go.

    A kept share no longer wanted, because the layer was turned off, moved to another environment or connection,
    or the environment's database changed, is marked removed, so its drop waits on a person like any other. Its
    filter is the worker's to set, from the latest build; a share that holds everything has none.
    """
    s = settings_for(conn, project_id)
    keep: int | None = None
    if s["through_share"]:
        row = conn.execute(
            "insert into environment_shares (environment_id, name, database_name, managed, for_semantic)"
            " values (%s, %s, %s, true, true)"
            " on conflict (environment_id, name) do update set managed = true, for_semantic = true,"
            " removed_at = null, database_name = excluded.database_name,"
            " access = 'restricted', visibility = 'hidden', update_mode = 'automatic'"
            " returning id",
            (s["semantic_environment_id"], share_name(s["target_database"]), s["target_database"]),
        ).fetchone()
        assert row is not None
        keep = row["id"]
        if s["semantic_tables"] == "all":
            conn.execute(
                "update environment_shares set include_pattern = null, secure_views = null where id = %s",
                (keep,),
            )
    conn.execute(
        "update environment_shares set removed_at = now() where for_semantic and removed_at is null"
        " and environment_id in (select id from environments where project_id = %s)"
        " and id is distinct from %s",
        (project_id, keep),
    )


def derived_grants(conn: Conn, share: dict[str, Any]) -> list[dict[str, Any]]:
    """The grant a kept semantic share needs: read for the semantic layer's connection's account."""
    row = conn.execute(
        "select c.id, c.username, e.connection_id as owner from environment_shares s"
        " join environments e on e.id = s.environment_id join projects p on p.semantic_environment_id = e.id"
        " join connections c on c.id = p.semantic_connection_id where s.id = %s and s.removed_at is null",
        (share["id"],),
    ).fetchone()
    if row is None or row["id"] == row["owner"]:
        return []
    return [
        {
            "grantee_type": "user",
            "grantee": row["username"],
            "environments": ["the semantic layer"],
            "connection_ids": [row["id"]],
        }
    ]


def _relations(manifest: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Each table the manifest reads, with the semantic model that reads it, or None for a time spine."""
    out: list[tuple[dict[str, Any], dict[str, Any] | None]] = [
        (m.get("node_relation") or {}, m) for m in manifest.get("semantic_models") or []
    ]
    out += [
        (t.get("node_relation") or {}, None)
        for t in (manifest.get("project_configuration") or {}).get("time_spines") or []
    ]
    return [(r, m) for r, m in out if r.get("alias") and r.get("schema_name")]


def _columns_read(expr: str | None, name: str) -> set[str] | None:
    """The columns an entity's, dimension's or measure's expression reads: its own name when it has none.
    None when the expression can't be parsed, so its table is shared whole rather than missing a column."""
    if not expr:
        return {name.lower()}
    try:
        tree = sqlglot.parse_one(expr, read="duckdb")
    except sqlglot.errors.ParseError:
        return None
    return {c.name.lower() for c in tree.find_all(sqlglot.exp.Column)}


def semantic_columns(manifest: dict[str, Any]) -> dict[str, set[str] | None]:
    """Per semantic model's table, as schema.table, the columns its entities, dimensions, measures and simple
    metrics read. None for a table whose columns couldn't all be worked out, which is then shared whole."""
    by_model: dict[str, set[str] | None] = {}
    tables: dict[str, str] = {}
    for relation, model in _relations(manifest):
        if model is None:
            continue
        table = f"{relation['schema_name']}.{relation['alias']}".lower()
        tables[model["name"]] = table
        found: set[str] | None = set()
        for kind in ("entities", "dimensions", "measures"):
            for item in model.get(kind) or []:
                cols = _columns_read(item.get("expr"), item.get("name") or "")
                found = None if cols is None or found is None else found | cols
        by_model[model["name"]] = found
    for metric in manifest.get("metrics") or []:
        params = metric.get("type_params") or {}
        owner = (params.get("metric_aggregation_params") or {}).get("semantic_model")
        found = by_model.get(owner) if isinstance(owner, str) else None
        if isinstance(owner, str) and found is not None:
            cols = _columns_read(params.get("expr"), metric.get("name") or "")
            by_model[owner] = None if cols is None else found | cols
    out: dict[str, set[str] | None] = {}
    for model, table in tables.items():
        cols, so_far = by_model[model], out.get(table, set())
        out[table] = None if cols is None or so_far is None else so_far | cols
    return out


def wanted_filter(
    manifest: dict[str, Any], database: str
) -> tuple[list[str], dict[str, set[str] | None], list[str]]:
    """What a filtered share of `database` holds for a semantic manifest: the include pattern (schema.table for each
    semantic model's table and time spine), the columns each semantic model's table needs, and the relations the
    manifest reads in other databases, which a share of this one can't hold."""
    pattern: set[str] = set()
    outside: set[str] = set()
    for relation, _ in _relations(manifest):
        if (relation.get("database") or database).lower() == database.lower():
            pattern.add(f"{relation['schema_name']}.{relation['alias']}".lower())
        else:
            outside.add(f"{relation['database']}.{relation['schema_name']}.{relation['alias']}")
    columns = {t: c for t, c in semantic_columns(manifest).items() if t in pattern}
    return sorted(pattern), columns, sorted(outside)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def secure_view_sql(table: str, columns: list[str]) -> str:
    """A secure view that replaces schema.table in a share with only these columns."""
    schema, name = table.split(".", 1)
    qualified = f"{_ident(schema)}.{_ident(name)}"
    return f"secure view replaces {qualified} as (select {', '.join(_ident(c) for c in columns)} from {qualified})"


def pattern_sql(pattern: list[str]) -> str:
    return "'" + ", ".join(pattern).replace("'", "''") + "'"


# Status and the query log


def status(conn: Conn, project_id: int) -> dict[str, Any]:
    """What the project page shows: the token, the share and what the worker last found."""
    s = settings_for(conn, project_id)
    out: dict[str, Any] = {"settings": s, "token": None, "share": None, "problems": [], "checked_at": None}
    if not s["on"]:
        return out
    out["token"] = conn.execute(
        "select t.*, t.minted_from is not distinct from c.token_secret_id as current from semantic_tokens t"
        " join connections c on c.id = t.connection_id where t.connection_id = %s",
        (s["semantic_connection_id"],),
    ).fetchone()
    out["share"] = conn.execute(
        "select * from environment_shares where environment_id = %s and for_semantic and removed_at is null",
        (s["semantic_environment_id"],),
    ).fetchone()
    found = conn.execute("select * from semantic_status where project_id = %s", (project_id,)).fetchone()
    if found:
        out["problems"], out["checked_at"] = found["problems"], found["checked_at"]
    out["built"] = conn.execute(
        "select run_id from environment_state where environment_id = %s", (s["semantic_environment_id"],)
    ).fetchone()
    return out


def recent_queries(conn: Conn, project_id: int, limit: int = 10) -> list[dict[str, Any]]:
    return conn.execute(
        "select q.*, t.label as token_label, u.display_name as owner from semantic_queries q"
        " left join api_tokens t on t.id = q.token_id left join users u on u.id = t.user_id"
        " where q.project_id = %s order by q.created_at desc, q.id desc limit %s",
        (project_id, limit),
    ).fetchall()


def log_query(
    conn: Conn,
    *,
    token_id: int,
    project_id: int,
    environment_id: int,
    tool: str,
    metrics: list[str],
    row_count: int | None,
    duration_ms: int,
    error: str | None,
    dimension: str | None = None,
    saved_query: str | None = None,
) -> None:
    conn.execute(
        "insert into semantic_queries (token_id, project_id, environment_id, tool, metrics, dimension, saved_query,"
        " row_count, duration_ms, error) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            token_id,
            project_id,
            environment_id,
            tool,
            metrics,
            dimension,
            saved_query,
            row_count,
            duration_ms,
            error,
        ),
    )


# Calling the service


def served(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """The environment a project's semantic layer serves, with what a call needs, or None when it's off."""
    return conn.execute(
        "select e.id, e.slug, e.name, e.for_viewers, s.run_id, t.sealed as query_token, t.error as token_error,"
        " t.minted_from is not distinct from c.token_secret_id as token_current"
        " from projects p join environments e on e.id = p.semantic_environment_id"
        " join connections c on c.id = p.semantic_connection_id"
        " left join environment_state s on s.environment_id = e.id"
        " left join semantic_tokens t on t.connection_id = c.id"
        " where p.id = %s",
        (project_id,),
    ).fetchone()


def _urllib(url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# Swappable so tests don't need the service running.
transport: Callable[[str, bytes, float], tuple[int, bytes]] = _urllib


def call(
    settings: Settings, op: str, env: dict[str, Any], args: dict[str, Any], *, token: bool
) -> dict[str, Any]:
    """One operation on the environment's latest build. `token` sends the sealed read-only token, to run SQL."""
    if env["run_id"] is None:
        raise SemanticError(
            "not_found", f"{env['name']} has no successful build yet, so it has no metrics to serve."
        )
    body: dict[str, Any] = {"op": op, "run_id": env["run_id"], "args": args}
    if token and env["query_token"] is not None and env["token_current"]:
        body["token"] = base64.b64encode(bytes(env["query_token"])).decode()
    try:
        status_code, raw = transport(f"{settings.semantic_url}/v1/call", json.dumps(body).encode(), TIMEOUT)
    except OSError as e:
        raise SemanticError("unavailable", f"The semantic layer isn't reachable: {e}") from e
    try:
        answer = json.loads(raw)
    except ValueError:
        raise SemanticError(
            "unavailable", f"The semantic layer answered {status_code} without JSON."
        ) from None
    if status_code == 200 and "result" in answer:
        return answer["result"]
    error = answer.get("error") or {}
    message = error.get("message") or f"The semantic layer answered {status_code}."
    if error.get("kind") == "unavailable" and env.get("token_error"):
        message += f" The worker's last attempt to make one failed: {env['token_error']}"
    raise SemanticError(error.get("kind") or "unavailable", message)
