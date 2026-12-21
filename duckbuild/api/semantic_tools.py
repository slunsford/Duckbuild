"""The semantic layer's tools: the query scope, the same ones the dbt MCP server offers.

Each takes the project by slug, or none while the token reaches one project, and runs against the environment the
project's semantic layer serves; naming that environment is optional. A viewer's token reaches only an environment
marked for viewers, since that's the data viewers read. Queries run read-only in MotherDuck, with a timeout and a
row cap, and each one is kept in the query log, not the audit log, since it changes nothing.
"""

import time
from typing import Any

from duckbuild import semantic
from duckbuild.api.registry import Call, ToolError, tool
from duckbuild.api.tools import PROJECT, _project

ENVIRONMENT = {
    "type": "string",
    "description": "The environment the project's semantic layer serves. May be left out.",
    "examples": ["prod"],
}
METRICS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Metric names, from list_metrics.",
    "examples": [["revenue"]],
}
SEARCH = {"type": "string", "description": "Only those whose name, label or description contains this."}
QUERY = {
    "project": PROJECT,
    "environment": ENVIRONMENT,
    "metrics": METRICS,
    "group_by": {
        "type": "array",
        "items": {"type": ["string", "object"]},
        "description": "Dimensions and entities to group by, from get_dimensions and get_entities: names such as"
        ' customer__region, or {name, grain} for a time dimension, e.g. {"name": "metric_time", "grain":'
        ' "month"}.',
        "examples": [["customer__region", {"name": "metric_time", "grain": "month"}]],
    },
    "order_by": {
        "type": "array",
        "items": {"type": ["string", "object"]},
        "description": "Metrics or group-bys to order by: names, or {name, descending}. A leading - also descends.",
    },
    "where": {
        "type": "string",
        "description": "A filter in MetricFlow's syntax, e.g. {{ Dimension('customer__region') }} = 'US'. It can"
        " refer only to the semantic layer's dimensions, entities and metrics.",
    },
    "start_time": {"type": "string", "description": "Only from this date or time on, e.g. 2026-01-01."},
    "end_time": {"type": "string", "description": "Only up to this date or time."},
    "limit": {"type": "integer", "description": "Rows per page, 1 to 5000. Default 100."},
    "offset": {
        "type": "integer",
        "description": "Rows to skip, to get a later page: the next_offset of the page before. Default 0.",
    },
}
HIDDEN = "{name} has no semantic layer. An admin turns it on in the project's settings."


def _served(call: Call) -> tuple[dict[str, Any], dict[str, Any]]:
    project = _project(call, call.text("project"))
    env = semantic.served(call.conn, project["id"])
    # A viewer reads only what's marked for viewers; anything else looks as if it isn't there.
    if env is None or (call.identity.user["role"] == "viewer" and not env["for_viewers"]):
        raise ToolError("not_found", HIDDEN.format(name=project["name"]))
    slug = call.text("environment")
    if slug and slug != env["slug"]:
        raise ToolError("invalid", f"{project['name']}'s semantic layer serves {env['slug']}, not {slug}.")
    # Nothing after this needs the call's connection until the service answers, so it goes back to the pool.
    call.release()
    return project, env


def _ask(
    call: Call, op: str, *, token: bool = False, served: tuple[dict[str, Any], dict[str, Any]] | None = None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    project, env = served or _served(call)
    args = {k: v for k, v in call.args.items() if k not in ("project", "environment")}
    try:
        return project, env, semantic.call(call.settings, op, env, args, token=token)
    except semantic.SemanticError as e:
        raise ToolError(e.kind if e.kind in ToolError.STATUS else "unavailable", e.message) from e


def _where(project: dict[str, Any], env: dict[str, Any]) -> dict[str, Any]:
    return {"project": project["slug"], "environment": env["slug"]}


@tool(
    "list_metrics",
    "query",
    "List Metrics",
    "The metrics the project's semantic layer serves, by name, with their labels, descriptions and domains. A page"
    " at a time: pass next as after for the one after it.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "search": SEARCH,
        "domain": {"type": "string", "description": "Only metrics in this domain."},
        "fields": {
            "type": "array",
            "items": {"type": "string", "enum": ["name", "label", "description", "type", "domains"]},
            "description": "Only these fields of each metric, to keep a broad listing small. The name always"
            " comes back. Default all.",
            "examples": [["name", "label"]],
        },
        "limit": {"type": "integer", "description": "Metrics per page, 1 to 500. Default 100."},
        "after": {"type": "string", "description": "The next of the page before, to get the one after it."},
    },
    read_only=True,
    open_world=True,
    untrusted=("metrics",),
)
def list_metrics(call: Call) -> dict[str, Any]:
    project, env, result = _ask(call, "list_metrics")
    return _where(project, env) | result


@tool(
    "get_dimensions",
    "query",
    "Get Dimensions",
    "The dimensions the given metrics can all be grouped and filtered by. A time dimension lists the grains it can be"
    " grouped by.",
    {"project": PROJECT, "environment": ENVIRONMENT, "metrics": METRICS, "search": SEARCH},
    ("metrics",),
    read_only=True,
    open_world=True,
    untrusted=("dimensions",),
)
def get_dimensions(call: Call) -> dict[str, Any]:
    project, env, result = _ask(call, "get_dimensions")
    return _where(project, env) | result


@tool(
    "get_entities",
    "query",
    "Get Entities",
    "The entities the given metrics can be grouped by, such as customer or order.",
    {"project": PROJECT, "environment": ENVIRONMENT, "metrics": METRICS, "search": SEARCH},
    ("metrics",),
    read_only=True,
    open_world=True,
    untrusted=("entities",),
)
def get_entities(call: Call) -> dict[str, Any]:
    project, env, result = _ask(call, "get_entities")
    return _where(project, env) | result


@tool(
    "query_metrics",
    "query",
    "Query Metrics",
    "Run a metric query and return its rows: metrics grouped by dimensions or entities, filtered and ordered, a"
    " page at a time. Pass next_offset as offset for the page after; total_rows says how many there are. Rows that"
    " tie on the order asked for are ordered by the group-bys, so pages never overlap. It runs read-only in"
    " MotherDuck, as the project's semantic layer connection, against what the environment last built, with a 60"
    " second timeout for each page. Read-only replicas can lag a build by a few minutes.",
    QUERY,
    ("metrics",),
    read_only=True,
    open_world=True,
    untrusted=("columns", "rows", "sql"),
)
def query_metrics(call: Call) -> dict[str, Any]:
    return _logged(call, "query_metrics")


@tool(
    "get_dimension_values",
    "query",
    "Get a Dimension's Values",
    "The distinct values a dimension takes, in order, to write a where filter against one. With metrics, only the"
    " values those metrics have data for. It reads MotherDuck as query_metrics does, with the same timeout, and is"
    " kept in the query log.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "dimension": {
            "type": "string",
            "description": "A dimension's name, from get_dimensions, such as customer__region, or a time dimension"
            " with its grain, such as metric_time__month.",
            "examples": ["customer__region"],
        },
        "metrics": {**METRICS, "description": "Only values these metrics have data for. May be left out."},
        "search": {"type": "string", "description": "Only values that contain this, ignoring case."},
        "limit": {"type": "integer", "description": "At most this many values, 1 to 1000. Default 100."},
    },
    ("dimension",),
    read_only=True,
    open_world=True,
    untrusted=("values",),
)
def get_dimension_values(call: Call) -> dict[str, Any]:
    return _logged(call, "get_dimension_values", rows="values")


@tool(
    "list_saved_queries",
    "query",
    "List Saved Queries",
    "The saved queries the project defines, by name, with the metrics, group-bys, filters, order and limit each"
    " runs. query_saved_query runs one.",
    {"project": PROJECT, "environment": ENVIRONMENT, "search": SEARCH},
    read_only=True,
    open_world=True,
    untrusted=("saved_queries",),
)
def list_saved_queries(call: Call) -> dict[str, Any]:
    project, env, result = _ask(call, "list_saved_queries")
    return _where(project, env) | result


@tool(
    "query_saved_query",
    "query",
    "Query a Saved Query",
    "Run a saved query by name and return its rows a page at a time, as query_metrics does, with the same timeout."
    " A where is added to the saved query's own filters, and an order_by replaces its own. Its own limit still caps"
    " the rows it returns in all; limit sets the page size.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "name": {
            "type": "string",
            "description": "A saved query's name, from list_saved_queries.",
            "examples": ["revenue_by_region"],
        },
        **{k: QUERY[k] for k in ("order_by", "where", "start_time", "end_time")},
        "limit": {
            "type": "integer",
            "description": "Rows per page, 1 to 5000. Default the saved query's own limit, or 100.",
        },
        "offset": QUERY["offset"],
    },
    ("name",),
    read_only=True,
    open_world=True,
    untrusted=("columns", "rows"),
)
def query_saved_query(call: Call) -> dict[str, Any]:
    return _logged(call, "query_saved_query")


def _logged(call: Call, op: str, rows: str | None = None) -> dict[str, Any]:
    """Run an operation that reads data, and keep it in the query log whether it worked or not. `rows` is the
    result's list to count, for one that returns no row_count."""
    project, env = _served(call)
    started = time.monotonic()
    error: str | None = None
    result: dict[str, Any] = {}
    try:
        project, env, result = _ask(call, op, token=True, served=(project, env))
    except ToolError as e:
        error = e.message
        raise
    finally:
        count = len(result[rows]) if rows and isinstance(result.get(rows), list) else result.get("row_count")
        # A saved query names its own metrics, which only the service's answer says.
        ran = result.get("metrics") if op == "query_saved_query" else None
        _log(call, project, env, ran, count, error, started)
    return _where(project, env) | result


def _log(
    call: Call,
    project: dict[str, Any],
    env: dict[str, Any],
    ran: list[str] | None,
    row_count: int | None,
    error: str | None,
    started: float,
) -> None:
    """Keep the query in the log, on a connection of its own so a failed call, which rolls back, is kept too. The
    call gave its own back before asking the service, so this is the only one it holds. `ran` is the metrics a saved
    query ran, which the call doesn't name."""
    metrics = ran if isinstance(ran, list) else call.args.get("metrics")
    with call.pool.connection() as conn:
        semantic.log_query(
            conn,
            token_id=call.identity.token_id,
            project_id=project["id"],
            environment_id=env["id"],
            tool=call.tool.name,
            metrics=[m for m in metrics if isinstance(m, str)] if isinstance(metrics, list) else [],
            row_count=row_count,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=error,
            dimension=call.text("dimension"),
            saved_query=call.text("name") if call.tool.name == "query_saved_query" else None,
        )


@tool(
    "get_metrics_compiled_sql",
    "query",
    "Get a Metric Query's SQL",
    "The DuckDB SQL a metric query compiles to, without running it. Takes the same arguments as query_metrics.",
    {k: v for k, v in QUERY.items() if k != "offset"}
    | {"limit": {"type": "integer", "description": "The SQL's limit, 1 to 5000. Default 100."}},
    ("metrics",),
    read_only=True,
    open_world=True,
    untrusted=("sql",),
)
def get_metrics_compiled_sql(call: Call) -> dict[str, Any]:
    project, env, result = _ask(call, "get_metrics_compiled_sql")
    return _where(project, env) | result
