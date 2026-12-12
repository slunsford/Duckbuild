"""The data diff: what a pull request's build changes in the data, model by model.

A pull request run builds what changed into a database or schemas of its own and defers the rest to its
environment. Afterwards, every model the run built is compared with the same model in the run it deferred to, in
one DuckDB connection as the environment's service account: row counts on each side, and, when the model has a
primary key, the rows only one side has and the rows whose values changed, per column. Without a key it compares
whole rows with EXCEPT ALL, so it can say what was added and removed but not what changed.

The key comes from the manifest: a primary key constraint, else a column with both unique and not_null tests,
else dbt_utils' unique_combination_of_columns, else the model's unique_key, else a column tested unique. A test
with a `where` covers only some rows, so it doesn't count. A key that turns out not to be unique gives way to the
next one.

Some columns change with time alone: a count of days since or until a date, or a metadata timestamp such as when a row was synced. When the job
says so, they're left out of the comparison. The name has to read as one and the values have to bear it out: every
changed day count moved by the same number of days, as many as could lie between the two builds, and every changed
metadata timestamp moved later.

What's stored is small and JSON-safe: counts, the columns with how many rows changed in each, and some sample
rows with long values cut short. The samples are the data itself, so only operators and admins see a diff, and
whoever reads them treats them as data.
"""

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb

from duckbuild.worker.errors import RunError

# Models compared per run; the rest are listed as not compared.
MAX_MODELS = 50
# How long one model's comparison may take before it's stopped.
MODEL_SECONDS = 120
# Sample rows of each kind per model, unless the job says otherwise.
SAMPLES = 20
MAX_VALUE = 120
# Columns shown in a sample row of rows added or removed.
SAMPLE_COLUMNS = 12
DIFFABLE = {"table", "view", "incremental", "snapshot", "materialized_view", "dynamic_table"}
# Words that make a column's name read as a day count, e.g. days_since_order or account_age.
DAY_WORDS = {"days", "age", "aging", "ageing", "tenure", "recency"}
# Words that make a timestamp's name read as when the pipeline handled the row, e.g. synced_at or _dbt_loaded_at.
# Not updated or created: those are usually business data, unless an underscore in front says otherwise.
METADATA_WORDS = {
    *(
        "synced",
        "sync",
        "loaded",
        "load",
        "ingested",
        "imported",
        "extracted",
        "inserted",
        "refreshed",
        "replicated",
    ),
    *("etl", "elt", "dbt", "fivetran", "airbyte", "dlt"),
}
# What a snapshot records about its rows' history, which is its data.
SNAPSHOT_COLUMNS = {"dbt_valid_from", "dbt_valid_to"}
NUMERIC = re.compile(r"U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|DECIMAL\(.*\)|FLOAT|DOUBLE")


def short_name(unique_id: str) -> str:
    return unique_id.split(".")[-1]


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def relation(node: dict[str, Any]) -> list[str] | None:
    """[database, schema, identifier] for a node, or None when it doesn't name a relation."""
    database, schema = node.get("database"), node.get("schema")
    name = node.get("alias") or node.get("identifier") or node.get("name")
    if not (database and schema and name):
        return None
    return [str(database), str(schema), str(name)]


def shown(rel: list[str] | None) -> str | None:
    return ".".join(rel) if rel else None


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    return []


def _tests(test: dict[str, Any], unique_id: str) -> bool:
    """Whether a test is about a node. dbt says so for a model's; a source's only has what it depends on."""
    if unique_id.startswith("source."):
        return (test.get("depends_on") or {}).get("nodes") == [unique_id]
    return test.get("attached_node") == unique_id


def primary_keys(manifest: dict[str, Any], unique_id: str) -> list[tuple[list[str], str]]:
    """The model's possible keys and where each came from (constraints, tests or config), the best first."""
    node = manifest.get("nodes", {}).get(unique_id) or {}
    keys: list[tuple[list[str], str]] = []

    def add(columns: list[str], source: str) -> None:
        if columns and all(set(columns) != set(k) for k, _ in keys):
            keys.append((columns, source))

    for constraint in node.get("constraints") or []:
        if constraint.get("type") == "primary_key":
            add(_as_list(constraint.get("columns")), "primary key constraint")
    for name, column in (node.get("columns") or {}).items():
        if any(c.get("type") == "primary_key" for c in column.get("constraints") or []):
            add([column.get("name") or name], "primary key constraint")

    unique: list[str] = []
    not_null: set[str] = set()
    combinations: list[list[str]] = []
    for test in manifest.get("nodes", {}).values():
        if test.get("resource_type") != "test" or not _tests(test, unique_id):
            continue
        if (test.get("config") or {}).get("where"):
            continue  # It says nothing about the rows it leaves out.
        meta = test.get("test_metadata") or {}
        column = test.get("column_name")
        if meta.get("name") == "unique" and column:
            unique.append(column)
        elif meta.get("name") == "not_null" and column:
            not_null.add(column)
        elif meta.get("name") == "unique_combination_of_columns" and (
            columns := _as_list((meta.get("kwargs") or {}).get("combination_of_columns"))
        ):
            combinations.append(columns)
    for column in sorted(c for c in unique if c in not_null):
        add([column], "unique and not_null tests")
    for columns in combinations:
        add(columns, "unique_combination_of_columns test")
    add(_as_list((node.get("config") or {}).get("unique_key")), "unique_key config")
    for column in sorted(unique):
        add([column], "unique test")
    return keys


def plan(
    head: dict[str, Any], base: dict[str, Any] | None, built: list[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """What to compare: one entry per model the run built, and the models the pull request removed.

    `head` is the pull request run's manifest, `base` the manifest of the run it deferred to. Returns (to compare,
    not compared), where a model with no counterpart in `base` is new and needs no query.
    """
    head_nodes = head.get("nodes", {})
    base_nodes = (base or {}).get("nodes", {})
    compare: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    for unique_id in sorted(set(built)):
        node = head_nodes.get(unique_id)
        if node is None or node.get("resource_type") not in ("model", "snapshot", "seed"):
            continue
        entry: dict[str, Any] = {"unique_id": unique_id, "name": short_name(unique_id)}
        materialized = (node.get("config") or {}).get("materialized") or "table"
        if node.get("resource_type") == "model" and materialized not in DIFFABLE:
            continue  # Ephemeral models build nothing to compare.
        entry["head_relation"] = relation(node)
        entry["view"] = materialized == "view"
        if unique_id not in base_nodes:
            other.append({**entry, "change": "added", "note": "New in this pull request."})
            continue
        entry["base_relation"] = relation(base_nodes[unique_id])
        if entry["head_relation"] is None or entry["base_relation"] is None:
            other.append({**entry, "change": "skipped", "note": "The manifest doesn't say where it's built."})
            continue
        if entry["head_relation"] == entry["base_relation"]:
            # Deferred, not rebuilt: it's the environment's own relation, so there's nothing to compare.
            continue
        keys = primary_keys(head, unique_id)
        entry["primary_key"], entry["key_source"] = keys[0] if keys else (None, None)
        entry["other_keys"] = keys[1:]
        compare.append(entry)
    for unique_id, node in sorted(base_nodes.items()):
        if node.get("resource_type") == "model" and unique_id not in head_nodes:
            other.append(
                {
                    "unique_id": unique_id,
                    "name": short_name(unique_id),
                    "base_relation": relation(node),
                    "change": "removed",
                    "note": "Removed in this pull request.",
                }
            )
    if len(compare) > MAX_MODELS:
        for entry in compare[MAX_MODELS:]:
            other.append(
                {
                    **entry,
                    "change": "skipped",
                    "note": f"Not compared: a run compares at most {MAX_MODELS} models.",
                }
            )
        compare = compare[:MAX_MODELS]
    return compare, other


# Columns that change with time alone


def _words(name: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)}


def is_metadata_time(name: str) -> bool:
    """Whether a timestamp's name reads as metadata about the row, such as when it was synced, not business data."""
    return name.lower() not in SNAPSHOT_COLUMNS and (
        name.startswith("_") or bool(_words(name) & METADATA_WORDS)
    )


def is_day_count(name: str) -> bool:
    """Whether a column's name reads as a count of days up to or from today. One over a window (orders_last_7_days)
    or a rate (age_per_visit) doesn't: those change with the data."""
    words = _words(name)
    return bool(words & DAY_WORDS) and "per" not in words and not any(w.isdigit() for w in words)


def days_between(base: tuple[datetime, datetime], head: tuple[datetime, datetime]) -> tuple[int, int] | None:
    """The fewest and most midnights between two builds, each known by when its run started and ended.

    The models' time zone isn't known, so this covers any. None when no midnight can lie between them.
    """
    day = timedelta(days=1)
    least = max(head[0] - base[1], timedelta(0)) // day
    most = -((base[0] - head[1]) // day)
    return (max(least, 1), most) if most >= 1 else None


# Raw tables a pull request's flights loaded


def source_keys(
    manifest: dict[str, Any] | None, databases: set[str], table: str
) -> list[tuple[list[str], str]]:
    """A raw table's possible keys from the tests of the dbt source that reads it, the best first. `table` is its
    schema and name, and `databases` what sources may call the database it's in."""
    for unique_id, source in ((manifest or {}).get("sources") or {}).items():
        name = f"{source.get('schema')}.{source.get('identifier') or source.get('name')}".lower()
        if name == table.lower() and str(source.get("database") or "").lower() in databases:
            return primary_keys(manifest or {}, unique_id)
    return []


def raw_entries(
    manifest: dict[str, Any] | None, tables: list[str], database: str, source_name: str, clone: str
) -> list[dict[str, Any]]:
    """What to compare of the raw tables a pull request's flights loaded (database.schema.table, as the
    environment's own), each in the clone with the same one in the environment's database."""
    out = []
    for table in tables[:MAX_MODELS]:
        _, schema, name = table.split(".", 2)
        keys = source_keys(manifest, {database.lower(), source_name.lower()}, f"{schema}.{name}")
        out.append(
            {
                "unique_id": f"raw.{schema}.{name}",
                "name": f"{schema}.{name}",
                "raw": True,
                "base_relation": [database, schema, name],
                "head_relation": [clone, schema, name],
                "primary_key": keys[0][0] if keys else None,
                "key_source": keys[0][1] if keys else None,
                "other_keys": keys[1:],
            }
        )
    return out


def _table_key(conn: duckdb.DuckDBPyConnection, rel: list[str]) -> list[str] | None:
    """A table's own primary key, if it has one."""
    row = conn.execute(
        "select constraint_column_names from duckdb_constraints() where constraint_type = 'PRIMARY KEY'"
        " and database_name = ? and schema_name = ? and table_name = ?",
        rel,
    ).fetchone()
    return list(row[0]) if row else None


# Comparing


def value(v: Any) -> Any:
    """A value as JSON can hold it, with long ones cut short."""
    if v is None or isinstance(v, bool | int | float):
        return v
    if isinstance(v, Decimal | UUID | datetime | date | time):
        text = str(v)
    elif isinstance(v, bytes):
        text = v.hex()
    elif isinstance(v, str):
        text = v
    else:
        try:
            text = json.dumps(v, default=str)
        except TypeError, ValueError:
            text = str(v)
    return text if len(text) <= MAX_VALUE else text[: MAX_VALUE - 1] + "…"


def _columns(conn: duckdb.DuckDBPyConnection, rel: list[str]) -> list[tuple[str, str]]:
    return conn.execute(
        "select column_name, data_type from information_schema.columns"
        " where table_catalog = ? and table_schema = ? and table_name = ? order by ordinal_position",
        rel,
    ).fetchall()


def _count(conn: duckdb.DuckDBPyConnection, query: str) -> int:
    row = conn.execute(query).fetchone()
    return int(row[0]) if row else 0


def compare(conn: duckdb.DuckDBPyConnection, entry: dict[str, Any]) -> dict[str, Any]:
    """Compare one model's two relations. Returns the entry with its counts, columns and samples."""
    base_rel, head_rel = entry["base_relation"], entry.get("head_read") or entry["head_relation"]
    base_cols, head_cols = _columns(conn, base_rel), _columns(conn, head_rel)
    out = {**entry, "change": "compared", "samples": {}}
    if not head_cols:
        return {**out, "change": "error", "note": f"{shown(head_rel)} wasn't found."}
    if not base_cols:
        return {**out, "change": "added", "note": f"{shown(base_rel)} doesn't exist yet."}
    base_types, head_types = dict(base_cols), dict(head_cols)
    common = [name for name, _ in head_cols if name in base_types]
    columns = [
        {
            "name": name,
            "base_type": base_types.get(name),
            "head_type": head_types.get(name),
            "changed": None,
            "skipped": None,
        }
        for name in [*(n for n, _ in head_cols), *(n for n, _ in base_cols if n not in head_types)]
    ]
    # The job's setting; 0 keeps no rows at all, only counts.
    sample_rows = int(entry.get("sample_rows", SAMPLES))
    base_sql = ".".join(quote(p) for p in base_rel)
    head_sql = ".".join(quote(p) for p in head_rel)
    out["base_rows"] = _count(conn, f"select count(*) from {base_sql}")
    out["head_rows"] = _count(conn, f"select count(*) from {head_sql}")

    def expr(name: str) -> str:
        # Types that differ compare as text, so an int that became a bigint isn't every row changed.
        q = quote(name)
        return q if base_types[name] == head_types[name] else f"cast({q} as varchar)"

    def problem(key: list[str]) -> str | None:
        """Why rows can't be matched by this key, or None when they can."""
        if missing := [k for k in key if k not in common]:
            return f"{', '.join(missing)} isn't in both"
        group = ", ".join(quote(k) for k in key)
        dupes = sum(
            _count(conn, f"select count(*) from (select 1 from {rel} group by {group} having count(*) > 1)")
            for rel in (base_sql, head_sql)
        )
        return f"{', '.join(key)} isn't unique" if dupes else None

    key = None
    problems: list[str] = []
    candidates = [(entry["primary_key"], entry["key_source"])] if entry.get("primary_key") else []
    candidates += entry.get("other_keys", [])
    if entry.get("raw") and (own := _table_key(conn, head_rel)):
        candidates = [(own, "the table's primary key"), *candidates]
    if candidates:
        for candidate, source in candidates:
            if why := problem(candidate):
                problems.append(why)
                continue
            key = out["primary_key"] = candidate
            out["key_source"] = source
            break
    if entry.get("skip_time_columns"):
        same = {c: head_types[c] for c in common if c not in (key or []) and base_types[c] == head_types[c]}
        skipped = _time_columns(conn, base_sql, head_sql, key, same, entry.get("days_between"))
        for column in columns:
            column["skipped"] = skipped.get(column["name"])
        common = [c for c in common if c not in skipped]
    if key:
        out.update(_compare_by_key(conn, base_sql, head_sql, key, common, columns, expr, sample_rows))
    else:
        out["primary_key"] = None
        if problems:
            out["note"] = f"{', '.join(problems)}, so whole rows were compared."
        out.update(_compare_rows(conn, base_sql, head_sql, common, expr, sample_rows))
    out["columns"] = columns
    return out


def _time_columns(conn, base_sql, head_sql, key, types, days) -> dict[str, str]:
    """The columns that changed with time alone, and how they moved. `types` has those with one type on both sides.

    A day count may not have moved in every row, such as one that stops at zero or when an order closes. Without a
    key there are no pairs of values to check, so day counts are compared as usual, and a metadata timestamp only has
    to have a later latest value.
    """
    stamps = [c for c, t in types.items() if t.startswith(("TIMESTAMP", "DATE")) and is_metadata_time(c)]
    counts = [c for c, t in types.items() if key and days and NUMERIC.fullmatch(t) and is_day_count(c)]
    if not stamps and not counts:
        return {}
    if not key:
        later = [
            f"(select max({quote(c)}) from {head_sql}) > (select max({quote(c)}) from {base_sql})"
            for c in stamps
        ]
        row = conn.execute(f"select {', '.join(later)}").fetchone()
        return {c: "later" for c, moved in zip(stamps, row, strict=True) if moved}

    join = " and ".join(f"b.{quote(k)} is not distinct from h.{quote(k)}" for k in key)
    parts = []
    for c in [*stamps, *counts]:
        b, h = f"b.{quote(c)}", f"h.{quote(c)}"
        differs = f"filter (where {b} is distinct from {h})"
        parts.append(f"count(*) {differs}")
        if c in stamps:
            parts += [f"count(*) filter (where {h} > {b})", "null", "null"]
        else:
            # A value that became null, or stopped being null, has no difference, so this counts fewer.
            moved = f"round(cast({h} as double) - cast({b} as double), 6)"
            parts += [f"{f}({moved}) {differs}" for f in ("count", "min", "max")]
    row = conn.execute(f"select {', '.join(parts)} from {base_sql} b join {head_sql} h on {join}").fetchone()
    out: dict[str, str] = {}
    for i, c in enumerate([*stamps, *counts]):
        changed, fitting, low, high = row[4 * i : 4 * i + 4]
        if not changed or changed != fitting:
            continue
        if c in stamps:
            out[c] = "later"
        elif low == high and days[0] <= abs(low) <= days[1] and low == int(low):
            out[c] = f"{int(low):+d} day{'s' if abs(low) != 1 else ''}"
    return out


def _compare_by_key(conn, base_sql, head_sql, key, common, columns, expr, sample_rows) -> dict[str, Any]:
    others = [c for c in common if c not in key]
    keys = [f"{quote(k)} as k{i}" for i, k in enumerate(key)]
    values = [f"{expr(c)} as c{i}" for i, c in enumerate(others)]
    row_hash = f"hash({', '.join(expr(c) for c in others)})" if others else "0"

    def side(rel: str) -> str:
        return f"select {', '.join([*keys, *values])}, {row_hash} as rowhash, true as present from {rel}"

    join = " and ".join(f"b.k{i} is not distinct from h.k{i}" for i in range(len(key)))
    both = "b.present and h.present"
    counts = [
        "count(*) filter (where b.present is null)",
        "count(*) filter (where h.present is null)",
        f"count(*) filter (where {both})",
        f"count(*) filter (where {both} and b.rowhash <> h.rowhash)",
        *(f"count(*) filter (where {both} and b.c{i} is distinct from h.c{i})" for i in range(len(others))),
    ]
    joined = f"({side(base_sql)}) b full join ({side(head_sql)}) h on {join}"
    row = conn.execute(f"select {', '.join(counts)} from {joined}").fetchone() or (0,) * len(counts)
    added, removed, matched, changed, *per_column = (int(n or 0) for n in row)
    by_name = dict(zip(others, per_column, strict=True))
    for column in columns:
        if column["name"] in by_name:
            column["changed"] = by_name[column["name"]]

    key_list = ", ".join(f"h.k{i}" for i in range(len(key)))
    base_key_list = ", ".join(f"b.k{i}" for i in range(len(key)))
    samples: dict[str, Any] = {}
    if added and sample_rows:
        samples["added"] = _rows(
            conn,
            f"select h.* exclude (rowhash, present) from {joined} where b.present is null"
            f" order by {key_list} limit {sample_rows}",
            [*key, *others],
        )
    if removed and sample_rows:
        samples["removed"] = _rows(
            conn,
            f"select b.* exclude (rowhash, present) from {joined} where h.present is null"
            f" order by {base_key_list} limit {sample_rows}",
            [*key, *others],
        )
    if changed and sample_rows:
        pairs = ", ".join(f"b.c{i}, h.c{i}" for i in range(len(others)))
        rows = conn.execute(
            f"select {key_list}, {pairs} from {joined} where {both} and b.rowhash <> h.rowhash"
            f" order by {key_list} limit {sample_rows}"
        ).fetchall()
        samples["changed"] = [
            {
                "key": {k: value(r[i]) for i, k in enumerate(key)},
                "values": [
                    {"column": c, "base": value(r[len(key) + 2 * i]), "head": value(r[len(key) + 2 * i + 1])}
                    for i, c in enumerate(others)
                    if r[len(key) + 2 * i] != r[len(key) + 2 * i + 1]
                ][:SAMPLE_COLUMNS],
            }
            for r in rows
        ]
    return {
        "added_rows": added,
        "removed_rows": removed,
        "matched_rows": matched,
        "changed_rows": changed,
        "samples": samples,
    }


def _compare_rows(conn, base_sql, head_sql, common, expr, sample_rows) -> dict[str, Any]:
    if not common:
        return {"note": "The two have no columns in common."}
    select = ", ".join(f"{expr(c)} as {quote(c)}" for c in common)
    only_head = f"select {select} from {head_sql} except all select {select} from {base_sql}"
    only_base = f"select {select} from {base_sql} except all select {select} from {head_sql}"
    added = _count(conn, f"select count(*) from ({only_head})")
    removed = _count(conn, f"select count(*) from ({only_base})")
    samples: dict[str, Any] = {}
    if added and sample_rows:
        samples["added"] = _rows(conn, f"{only_head} limit {sample_rows}", common)
    if removed and sample_rows:
        samples["removed"] = _rows(conn, f"{only_base} limit {sample_rows}", common)
    return {"added_rows": added, "removed_rows": removed, "samples": samples}


def _rows(conn: duckdb.DuckDBPyConnection, query: str, names: list[str]) -> list[dict[str, Any]]:
    return [
        {n: value(v) for n, v in list(zip(names, row, strict=False))[:SAMPLE_COLUMNS]}
        for row in conn.execute(query).fetchall()
    ]


def compare_all(
    conn: duckdb.DuckDBPyConnection,
    entries: list[dict[str, Any]],
    should_stop: Callable[[], bool] = lambda: False,
    seconds: float = MODEL_SECONDS,
) -> list[dict[str, Any]]:
    """Compare each model in turn. One that fails or takes too long is recorded as such; the rest go on."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        if should_stop():
            out.append({**entry, "change": "skipped", "note": "Not compared: the run was cancelled."})
            continue
        if entry.get("problem"):
            out.append({**entry, "change": "error", "note": entry["problem"]})
            continue
        timed_out = threading.Event()

        def stop(timed_out: threading.Event = timed_out) -> None:
            timed_out.set()
            conn.interrupt()

        timer = threading.Timer(seconds, stop)
        timer.start()
        try:
            out.append(compare(conn, entry))
        except duckdb.Error as e:
            note = (
                f"Stopped after {int(seconds)} seconds." if timed_out.is_set() else f"Couldn't compare: {e}"
            )
            out.append({**entry, "change": "error", "note": note[:500]})
        finally:
            timer.cancel()
    return out


@dataclass
class Reads:
    """What the environment's builds attach, so its views read what they're meant to. When the pull request's build
    read a clone of the raw database under the same name, `built` is what that attached, and `copies` the database and
    schema its views are copied into: a view keeps only the name it reads, so anywhere else it reads the
    environment's."""

    attachments: list[dict[str, Any]]
    built: list[dict[str, Any]] | None = None
    copies: list[str] | None = None


def _session(token: str, work_dir: Path, attachments: list[dict[str, Any]], databases: list[str]) -> Any:
    """A connection with these attachments, and each database under its own name too."""
    from duckbuild.worker.motherduck import connect_as

    main, *others = dict.fromkeys(databases)
    found = {a["alias"]: a for a in attachments if a["alias"] != main}
    for name in others:
        found.setdefault(name, {"alias": name, "source": f"md:{name}"})
    return connect_as(token, work_dir, main, list(found.values()))


def copy_views(
    conn: duckdb.DuckDBPyConnection,
    entries: list[dict[str, Any]],
    location: list[str],
    seconds: float = MODEL_SECONDS,
) -> list[dict[str, Any]]:
    """Copy each view a pull request built into a table, read as its build reads it, for comparing. One that can't be
    copied says why, and isn't compared."""
    conn.execute(f"create schema if not exists {quote(location[0])}.{quote(location[1])}")
    out = []
    for entry in entries:
        if entry.get("view"):
            copy = [*location, f"{entry['name']}__built"]
            timer = threading.Timer(seconds, conn.interrupt)
            timer.start()
            try:
                into, built = (".".join(quote(p) for p in rel) for rel in (copy, entry["head_relation"]))
                conn.execute(f"create or replace table {into} as select * from {built}")
                entry = {**entry, "head_read": copy}
            except duckdb.Error as e:
                entry = {**entry, "problem": f"Couldn't read the view: {str(e)[:400]}"}
            finally:
                timer.cancel()
        out.append(entry)
    return out


def run_diff(
    token: str,
    entries: list[dict[str, Any]],
    work_dir: Path,
    should_stop: Callable[[], bool],
    reads: Reads,
) -> list[dict[str, Any]]:
    """Compare the models as the token's account, which sees its own databases and the pull request's."""
    if not entries:
        return []
    try:
        if reads.built is not None and reads.copies and any(e.get("view") for e in entries):
            heads = [e["head_relation"][0] for e in entries if e.get("view")]
            with _session(token, work_dir, reads.built, [reads.copies[0], *heads]) as conn:
                entries = copy_views(conn, entries, reads.copies)
        names = [e[side][0] for side in ("head_relation", "base_relation") for e in entries]
        with _session(token, work_dir, reads.attachments, names) as conn:
            return compare_all(conn, entries, should_stop)
    except duckdb.Error as e:
        raise RunError(f"Couldn't compare the data: {e}") from e


def load_manifest(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except OSError, ValueError:
        return None


# Saving a diff to MotherDuck: every differing row, in tables beside the pull request's build.

SAVE_SCHEMA = "duckbuild_diff"


def save_location(
    database_override: str | None, schema_override: str | None, target_database: str
) -> list[str]:
    """[database, schema] for a pull request's saved diff, where its cleanup drops it with the rest.

    A pull request's own database gets a schema in it. In schema mode it's one more schema named for the pull
    request, `ci_pr_<n>_diff`, which cleanup claims like the build's own.
    """
    if database_override:
        return [database_override, SAVE_SCHEMA]
    assert schema_override is not None
    return [target_database, f"{schema_override}_diff"]


def _split(relation: str) -> list[str]:
    return relation.split(".")


def save_statements(model: dict[str, Any], location: list[str]) -> list[tuple[str, str]]:
    """(table name, CREATE TABLE AS) for one compared model: its rows added, removed and, with a key, changed.

    The SQL runs in MotherDuck, so the rows never leave it. It reads both relations as they are when it runs.
    """
    base = ".".join(quote(p) for p in _split(model["base_relation"]))
    head = ".".join(quote(p) for p in _split(model.get("head_read") or model["head_relation"]))
    types = {c["name"]: (c["base_type"], c["head_type"]) for c in model["columns"]}
    skipped = {c["name"] for c in model["columns"] if c.get("skipped")}
    common = [n for n, (b, h) in types.items() if b is not None and h is not None and n not in skipped]
    if not common:
        return []

    def expr(alias: str, name: str) -> str:
        b, h = types[name]
        q = f"{alias}.{quote(name)}"
        return q if b == h else f"cast({q} as varchar)"

    def table(kind: str) -> tuple[str, str]:
        name = f"{model['name']}__{kind}"
        return name, f"create or replace table {quote(location[0])}.{quote(location[1])}.{quote(name)} as "

    key = model.get("primary_key")
    out: list[tuple[str, str]] = []
    if key:
        match = " and ".join(f"b.{quote(k)} is not distinct from h.{quote(k)}" for k in key)
        name, create = table("added")
        out.append(
            (
                name,
                f"{create}select h.* from {head} h where not exists (select 1 from {base} b where {match})",
            )
        )
        name, create = table("removed")
        out.append(
            (
                name,
                f"{create}select b.* from {base} b where not exists (select 1 from {head} h where {match})",
            )
        )
        others = [c for c in common if c not in key]
        if others:
            pairs = ", ".join(
                f"{expr('b', c)} as {quote(c + '__before')}, {expr('h', c)} as {quote(c + '__after')}"
                for c in others
            )
            differ = " or ".join(f"{expr('b', c)} is distinct from {expr('h', c)}" for c in others)
            keys = ", ".join(f"h.{quote(k)}" for k in key)
            name, create = table("changed")
            out.append(
                (
                    name,
                    f"{create}select {keys}, {pairs} from {base} b join {head} h on {match} where {differ}",
                )
            )
    else:
        h_cols = ", ".join(f"{expr('h', c)} as {quote(c)}" for c in common)
        b_cols = ", ".join(f"{expr('b', c)} as {quote(c)}" for c in common)
        name, create = table("added")
        out.append((name, f"{create}select {h_cols} from {head} h except all select {b_cols} from {base} b"))
        name, create = table("removed")
        out.append((name, f"{create}select {b_cols} from {base} b except all select {h_cols} from {head} h"))
    return out


def save(
    conn: duckdb.DuckDBPyConnection,
    models: list[dict[str, Any]],
    location: list[str],
    log: Callable[[str], None],
) -> list[str]:
    """Write each changed model's differing rows into tables at `location`. Returns the tables made.

    A model that fails is logged and the rest go on.
    """
    conn.execute(f"create schema if not exists {quote(location[0])}.{quote(location[1])}")
    made: list[str] = []
    for model in models:
        for name, sql in save_statements(model, location):
            try:
                conn.execute(sql)
            except duckdb.Error as e:
                log(f"Couldn't save {name}: {str(e)[:300]}")
                continue
            row = conn.execute(
                f"select count(*) from {quote(location[0])}.{quote(location[1])}.{quote(name)}"
            ).fetchone()
            log(f"Saved {'.'.join(location)}.{name}: {int(row[0]) if row else 0:,} rows")
            made.append(name)
    return made


def run_save(
    token: str,
    models: list[dict[str, Any]],
    location: list[str],
    work_dir: Path,
    log: Callable[[str], None],
    reads: Reads,
) -> list[str]:
    names = [_split(m[side])[0] for side in ("head_relation", "base_relation") for m in models]
    with _session(token, work_dir, reads.attachments, [location[0], *names]) as conn:
        try:
            return save(conn, models, location, log)
        except duckdb.Error as e:
            raise RunError(f"Couldn't save the diff: {e}") from e
