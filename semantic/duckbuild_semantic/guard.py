"""What a compiled metric query may read.

MetricFlow's `where` filters are SQL written by whoever calls the tool, and the query runs as the environment's
service account, which can read more than the semantic layer exposes: its other databases, the raw data it builds
from. So before a query runs, its SQL is parsed and refused unless it is one SELECT that reads only the tables the
semantic manifest names (its semantic models and time spines), and calls no function that reaches anywhere else,
such as query_table() or read_csv(). The session itself also has external access turned off, so files and URLs are
out of reach whatever this misses.
"""

from typing import Any

import sqlglot
from sqlglot import exp

# Table functions MetricFlow itself may use, e.g. to build a time spine when a project has no table for one.
SAFE_TABLE_FUNCTIONS = frozenset({"range", "generate_series", "unnest"})
# Functions that read something other than the query's own tables, or say something about the session.
DENIED_FUNCTIONS = frozenset(
    {
        "query",
        "query_table",
        "glob",
        "getenv",
        "sniff_csv",
        "parquet_scan",
        "parquet_metadata",
        "parquet_schema",
        "current_setting",
        "which_secret",
        "load_aws_credentials",
    }
)
DENIED_PREFIXES = ("read_", "duckdb_", "pragma_", "md_", "iceberg_", "delta_", "st_read")


class Refused(Exception):
    """The SQL reads something it shouldn't, as a sentence."""


def allowed_relations(manifest: dict[str, Any]) -> set[tuple[str, str, str]]:
    """(database, schema, table), lowercased, for every table the semantic manifest names."""
    out: set[tuple[str, str, str]] = set()

    def add(relation: dict[str, Any] | None) -> None:
        if relation and relation.get("alias") and relation.get("schema_name"):
            out.add(
                (
                    (relation.get("database") or "").lower(),
                    relation["schema_name"].lower(),
                    relation["alias"].lower(),
                )
            )

    for model in manifest.get("semantic_models") or []:
        add(model.get("node_relation"))
    config = manifest.get("project_configuration") or {}
    for spine in config.get("time_spines") or []:
        add(spine.get("node_relation"))
    for legacy in config.get("time_spine_table_configurations") or []:
        parts = (legacy.get("location") or "").split(".")
        if len(parts) == 3:
            out.add(tuple(p.strip('"').lower() for p in parts))  # type: ignore[arg-type]
    return out


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


def _denied(name: str) -> bool:
    return name in DENIED_FUNCTIONS or name.startswith(DENIED_PREFIXES)


def check(sql: str, allowed: set[tuple[str, str, str]]) -> None:
    """Raise Refused unless `sql` is a single SELECT reading only `allowed` tables."""
    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise Refused(f"The compiled SQL couldn't be checked, so it wasn't run: {e}") from e
    if len(statements) != 1:
        raise Refused("A metric query compiles to one statement; this has more, so it wasn't run.")
    tree = statements[0]
    if not isinstance(tree, exp.Query):
        raise Refused("A metric query only reads; this isn't a SELECT, so it wasn't run.")

    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    databases = {d for d, _, _ in allowed}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            # A table function in FROM, e.g. range(…).
            name = _function_name(table.this) if isinstance(table.this, exp.Func) else table.this.sql()
            if name.lower() not in SAFE_TABLE_FUNCTIONS:
                raise Refused(f"The query calls {name}(), which the semantic layer doesn't allow.")
            continue
        name, schema, database = table.name.lower(), table.db.lower(), table.catalog.lower()
        if not schema and not database and name in ctes:
            continue
        if (database, schema, name) in allowed:
            continue
        # A relation without a database is read from the default one; allow it only when that's unambiguous.
        if not database and len(databases) == 1 and (next(iter(databases)), schema, name) in allowed:
            continue
        shown = ".".join(p for p in (table.catalog, table.db, table.name) if p)
        raise Refused(
            f"The query reads {shown}, which no semantic model or time spine names. Filters can refer only to"
            " the semantic layer's own dimensions, entities and metrics."
        )
    for func in tree.find_all(exp.Func):
        name = _function_name(func)
        if _denied(name):
            raise Refused(f"The query calls {name}(), which the semantic layer doesn't allow.")
    for node in tree.find_all(exp.Command, exp.Pragma, exp.Set):
        raise Refused(f"The query contains {node.key.upper()}, which the semantic layer doesn't allow.")
