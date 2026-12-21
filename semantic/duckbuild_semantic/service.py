"""The semantic layer: MetricFlow over an environment's semantic manifest, run read-only in MotherDuck.

The web app checks the API token and its scope, then asks this service for one operation on one run's semantic
manifest, the run that last built the environment. Listing metrics, dimensions, entities and saved queries and
compiling a query need only the manifest. Running a query also needs the sealed read-scaling token the worker minted from the
environment's connection, which only this service can open: it is short-lived and can only read.

A query's SQL is checked before it runs (see guard), and runs in a session with external access turned off and its
settings locked, under a timeout and a row cap.
"""

import base64
import datetime as dt
import hashlib
import json
import logging
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
from metricflow.engine.metricflow_engine import (
    MetricFlowEngine,
    MetricFlowExplainResult,
    MetricFlowQueryRequest,
    OutputColumnOrderMode,
)
from metricflow.protocols.sql_client import SqlEngine
from metricflow.sql.render.duckdb_renderer import DuckDbSqlPlanRenderer
from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest
from metricflow_semantics.model.semantic_manifest_lookup import SemanticManifestLookup
from nacl.public import PrivateKey, SealedBox

from duckbuild_semantic import guard

log = logging.getLogger(__name__)

MAX_ROWS = 5000
DEFAULT_ROWS = 100
# Each row of a page carries how many there are in all, under a name a query's own columns won't take.
TOTAL_COLUMN = "duckbuild_total_rows__"
# A page of list_metrics, and the fields it can return: a broad listing often needs only names and labels.
MAX_LISTED = 500
DEFAULT_LISTED = 100
METRIC_FIELDS = ("name", "label", "description", "type", "domains")
# The distinct values of a dimension, for writing a filter against one.
MAX_VALUES = 1000
DEFAULT_VALUES = 100
QUERY_TIMEOUT = 60.0
# How many environments' engines and accounts' connections to keep open.
ENGINES_KEPT = 8
CONNECTIONS_KEPT = 16
GRAINS = ("nanosecond", "microsecond", "millisecond", "second", "minute", "hour", "day", "week", "month",
          "quarter", "year")  # fmt: skip
MESSAGE_MAX = 4000


class ServiceError(Exception):
    """A request that can't be done, with a sentence saying why. `kind` matches the API's error kinds."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message[:MESSAGE_MAX]


class _CompileOnly:
    """MetricFlow wants a SQL client to know the dialect. Queries are run here, not through it."""

    sql_engine_type = SqlEngine.DUCKDB
    sql_plan_renderer = DuckDbSqlPlanRenderer()

    def render_bind_parameter_key(self, key: str) -> str:
        return f"${key}"

    def query(self, *_: Any, **__: Any) -> Any:
        raise NotImplementedError

    execute = dry_run = query

    def close(self) -> None:
        pass


@dataclass
class Loaded:
    engine: MetricFlowEngine
    manifest: dict[str, Any]
    allowed: set[tuple[str, str, str]]
    mtime: float


def _domains(meta: dict[str, Any]) -> list[str]:
    """A metric's domains: `domain: sales` in its meta, or flags such as `domain_sales: true`."""
    out: list[str] = []
    if isinstance(meta.get("domain"), str) and meta["domain"].strip():
        out.append(meta["domain"].strip())
    out += [k.removeprefix("domain_") for k, v in meta.items() if k.startswith("domain_") and v is True]
    return out


def _matches(search: str | None, *texts: str | None) -> bool:
    if not search:
        return True
    needle = search.lower()
    return any(needle in (t or "").lower() for t in texts)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return None
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


def _strings(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ServiceError("invalid", f"{name} should be a list of names.")
    return [v.strip() for v in value]


def lock_down(conn: duckdb.DuckDBPyConnection) -> None:
    """No files, URLs or extension installs from here on, and no way to turn them back on."""
    for statement in (
        "set enable_external_access = false",
        "set autoinstall_known_extensions = false",
        "set autoload_known_extensions = false",
        "set lock_configuration = true",
    ):
        conn.execute(statement)


def duckdb_home() -> Path:
    """Where DuckDB keeps its extensions. The image's user has no home directory, so it can't default to ~/.duckdb."""
    home = Path(tempfile.gettempdir()) / "duckbuild-semantic"
    (home / "extensions").mkdir(parents=True, exist_ok=True)
    return home


def connect_motherduck(token: str) -> duckdb.DuckDBPyConnection:
    """A locked-down connection as the read-scaling token's account. The token goes in config, never a string."""
    session = hashlib.sha256(token.encode()).hexdigest()[:16]
    home = duckdb_home()
    conn = duckdb.connect(
        f"md:?session_name=semantic_{session}",
        config={
            "motherduck_token": token,
            "home_directory": str(home),
            "extension_directory": str(home / "extensions"),
        },
    )
    lock_down(conn)
    return conn


class Service:
    def __init__(
        self,
        artifacts_dir: Path,
        private_key: str | None,
        connect: Callable[[str], duckdb.DuckDBPyConnection] = connect_motherduck,
        timeout: float = QUERY_TIMEOUT,
    ):
        self.artifacts_dir = artifacts_dir
        self.box = SealedBox(PrivateKey(base64.b64decode(private_key))) if private_key else None
        self.connect = connect
        self.timeout = timeout
        self._engines: OrderedDict[int, Loaded] = OrderedDict()
        self._connections: OrderedDict[str, duckdb.DuckDBPyConnection] = OrderedDict()
        self._lock = threading.Lock()
        # MetricFlow numbers the parts of a plan with a process-wide counter, so plans are made one at a time.
        self._plan_lock = threading.Lock()

    # Manifests

    def load(self, run_id: int) -> Loaded:
        path = self.artifacts_dir / "runs" / str(int(run_id)) / "semantic_manifest.json"
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            raise ServiceError(
                "not_found", "The environment's last build kept no semantic manifest. Run a build first."
            ) from None
        with self._lock:
            found = self._engines.get(run_id)
            if found and found.mtime == mtime:
                self._engines.move_to_end(run_id)
                return found
        raw = path.read_text()
        manifest = json.loads(raw)
        started = time.monotonic()
        with self._plan_lock:
            try:
                parsed = parse_manifest_from_dbt_generated_manifest(raw)
                engine = MetricFlowEngine(SemanticManifestLookup(parsed), _CompileOnly())
            except Exception as e:
                raise ServiceError("invalid", f"MetricFlow couldn't read the semantic manifest: {e}") from e
        log.info("Loaded run %s's semantic manifest in %.1fs", run_id, time.monotonic() - started)
        loaded = Loaded(engine, manifest, guard.allowed_relations(manifest), mtime)
        with self._lock:
            self._engines[run_id] = loaded
            while len(self._engines) > ENGINES_KEPT:
                self._engines.popitem(last=False)
        return loaded

    # Listing

    def list_metrics(self, run_id: int, args: dict[str, Any]) -> dict[str, Any]:
        """A page of the metrics, by name. `next` is the name to pass as `after` for the page after it."""
        loaded = self.load(run_id)
        limit = args.get("limit", DEFAULT_LISTED)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LISTED:
            raise ServiceError("invalid", f"limit should be a whole number from 1 to {MAX_LISTED}.")
        asked = _strings(args.get("fields"), "fields")
        unknown = [f for f in asked if f not in METRIC_FIELDS]
        if unknown:
            raise ServiceError(
                "invalid", f"There's no field {', '.join(unknown)}. Choose from {', '.join(METRIC_FIELDS)}."
            )
        # The name always comes back, since it's what every other tool takes.
        fields = [f for f in METRIC_FIELDS if f == "name" or f in asked] if asked else list(METRIC_FIELDS)
        search, domain = args.get("search"), args.get("domain")
        out = []
        for m in loaded.engine.list_metrics(include_dimensions=False):
            meta = (m.config.meta if m.config else None) or {}
            domains = _domains(meta)
            if not _matches(search, m.name, m.label, m.description):
                continue
            if domain and domain.lower() not in (d.lower() for d in domains):
                continue
            out.append(
                {
                    "name": m.name,
                    "label": m.label,
                    "description": m.description,
                    "type": m.type.value,
                    "domains": domains,
                }
            )
        out.sort(key=lambda m: m["name"])
        total = len(out)
        after = args.get("after")
        if after is not None:
            if not isinstance(after, str):
                raise ServiceError("invalid", "after should be a metric's name, the next of the last page.")
            out = [m for m in out if m["name"] > after]
        page = out[:limit]
        return {
            "metrics": [{k: m[k] for k in fields} for m in page],
            "total": total,
            "next": page[-1]["name"] if len(out) > limit else None,
        }

    def _check_metrics(self, loaded: Loaded, metrics: list[str]) -> None:
        if not metrics:
            raise ServiceError("invalid", "Name at least one metric. list_metrics shows them.")
        known = {m.name for m in loaded.engine.list_metrics(include_dimensions=False)}
        unknown = [m for m in metrics if m not in known]
        if unknown:
            raise ServiceError(
                "not_found", f"There's no metric {', '.join(unknown)}. list_metrics shows them."
            )

    def get_dimensions(self, run_id: int, args: dict[str, Any]) -> dict[str, Any]:
        loaded = self.load(run_id)
        metrics = _strings(args.get("metrics"), "metrics")
        self._check_metrics(loaded, metrics)
        with self._plan_lock:
            found = loaded.engine.simple_dimensions_for_metrics(metrics)
        by_name: dict[str, dict[str, Any]] = {}
        for d in found:
            is_time = d.type.value == "time"
            name = d.granularity_free_dunder_name if is_time else d.dunder_name
            if not _matches(args.get("search"), name, d.label, d.description):
                continue
            entry = by_name.setdefault(
                name,
                {
                    "name": name,
                    "label": d.label,
                    "description": d.description,
                    "type": "time_dimension" if is_time else "dimension",
                    "grains": [],
                },
            )
            grain = d.type_params.time_granularity.value if is_time and d.type_params else None
            if grain and grain in GRAINS:
                # A time dimension can be grouped by its own grain or any coarser one.
                for g in GRAINS[GRAINS.index(grain) :]:
                    if g not in entry["grains"]:
                        entry["grains"].append(g)
        for entry in by_name.values():
            entry["grains"].sort(key=GRAINS.index)
        return {"metrics": metrics, "dimensions": sorted(by_name.values(), key=lambda d: d["name"])}

    def get_entities(self, run_id: int, args: dict[str, Any]) -> dict[str, Any]:
        loaded = self.load(run_id)
        metrics = _strings(args.get("metrics"), "metrics")
        self._check_metrics(loaded, metrics)
        with self._plan_lock:
            found = loaded.engine.entities_for_metrics(metrics)
        out: dict[str, dict[str, Any]] = {}
        for e in found:
            if e.name in out or not _matches(args.get("search"), e.name, e.description):
                continue
            out[e.name] = {"name": e.name, "description": e.description, "type": e.type.value}
        return {"metrics": metrics, "entities": sorted(out.values(), key=lambda e: e["name"])}

    # Saved queries

    def _saved(self, loaded: Loaded) -> list[dict[str, Any]]:
        out = []
        for q in loaded.engine.list_saved_queries():
            params = q.query_params
            where = params.where.where_filters if params.where else []
            out.append(
                {
                    "name": q.name,
                    "label": q.label,
                    "description": q.description,
                    "metrics": list(params.metrics),
                    "group_by": list(params.group_by),
                    "where": [f.where_sql_template for f in where],
                    "order_by": list(params.order_by),
                    "limit": params.limit,
                }
            )
        return out

    def list_saved_queries(self, run_id: int, args: dict[str, Any]) -> dict[str, Any]:
        """The saved queries the project defines, by name, with the metrics, group-bys and filters each runs."""
        loaded = self.load(run_id)
        search = args.get("search")
        if search is not None and not isinstance(search, str):
            raise ServiceError("invalid", "search should be text.")
        found = [q for q in self._saved(loaded) if _matches(search, q["name"], q["label"], q["description"])]
        return {"saved_queries": found}

    def query_saved_query(
        self, run_id: int, args: dict[str, Any], sealed_token: str | None
    ) -> dict[str, Any]:
        """Run a saved query by name. A where is added to its own filters; an order_by or limit replaces its own."""
        loaded = self.load(run_id)
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ServiceError("invalid", "Name a saved query. list_saved_queries shows them.")
        found = next((q for q in self._saved(loaded) if q["name"] == name.strip()), None)
        if found is None:
            raise ServiceError(
                "not_found", f"There's no saved query {name.strip()}. list_saved_queries shows them."
            )
        # Its own limit caps the rows it returns in all, as part of what it asks; a page is that many rows unless
        # a limit is asked for, within the row cap.
        own = found["limit"]
        order_by, where, limit, offset, times = self._shaping(
            args, min(own, MAX_ROWS) if isinstance(own, int) and own > 0 else DEFAULT_ROWS
        )
        request = MetricFlowQueryRequest.create(
            saved_query_name=found["name"],
            # MetricFlow keeps the saved query's order unless it's given one.
            order_by_names=order_by or None,
            where_constraints=[where] if where else None,
            time_constraint_start=times["start_time"],
            time_constraint_end=times["end_time"],
            output_column_order_mode=OutputColumnOrderMode.INPUT_ORDER,
        )
        result = self._query(loaded, request, limit, offset, sealed_token)
        return {"saved_query": found["name"], "metrics": found["metrics"]} | result

    # Queries

    def _request(
        self, args: dict[str, Any], *, paged: bool = False
    ) -> tuple[MetricFlowQueryRequest, int, int]:
        """MetricFlow's request for the tool's arguments, with the page's limit and offset. A paged request leaves
        the limit out of the SQL, for _query to take its page of the whole result."""
        metrics = _strings(args.get("metrics"), "metrics")
        if not metrics:
            raise ServiceError("invalid", "Name at least one metric. list_metrics shows them.")
        group_by = self._group_by(args)
        order_by, where, limit, offset, times = self._shaping(args, DEFAULT_ROWS)
        request = MetricFlowQueryRequest.create(
            metric_names=metrics,
            group_by_names=group_by or None,
            order_by_names=order_by or None,
            where_constraints=[where] if where else None,
            time_constraint_start=times["start_time"],
            time_constraint_end=times["end_time"],
            limit=None if paged else limit,
            # Group-bys in the order asked for, then the metrics.
            output_column_order_mode=OutputColumnOrderMode.INPUT_ORDER,
        )
        return request, limit, offset

    def _group_by(self, args: dict[str, Any]) -> list[str]:
        group_by: list[str] = []
        for item in args.get("group_by") or []:
            if isinstance(item, str) and item.strip():
                group_by.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                name, grain = item["name"].strip(), item.get("grain")
                if grain:
                    if not isinstance(grain, str) or grain.lower() not in GRAINS:
                        raise ServiceError("invalid", f"grain should be one of {', '.join(GRAINS[6:])}.")
                    name = f"{name}__{grain.lower()}"
                group_by.append(name)
            else:
                raise ServiceError(
                    "invalid", "group_by should be a list of names, or of {name, grain} objects."
                )
        return group_by

    def _shaping(
        self, args: dict[str, Any], default_limit: int
    ) -> tuple[list[str], str | None, int, int, dict[str, dt.datetime | None]]:
        """A query's order, filter, row limit, offset and time window, as asked for."""
        order_by: list[str] = []
        for item in args.get("order_by") or []:
            if isinstance(item, str) and item.strip():
                order_by.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                order_by.append(("-" if item.get("descending") else "") + item["name"].strip())
            else:
                raise ServiceError(
                    "invalid", "order_by should be a list of names, or of {name, descending} objects."
                )
        where = args.get("where")
        if where is not None and not isinstance(where, str):
            raise ServiceError("invalid", "where should be a filter, as a string.")
        limit = args.get("limit", default_limit)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ROWS:
            raise ServiceError("invalid", f"limit should be a whole number from 1 to {MAX_ROWS}.")
        offset = args.get("offset", 0)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ServiceError("invalid", "offset should be a whole number, 0 or more.")
        times: dict[str, dt.datetime | None] = {}
        for key in ("start_time", "end_time"):
            value = args.get(key)
            if value is None:
                times[key] = None
                continue
            try:
                times[key] = dt.datetime.fromisoformat(value)
            except TypeError, ValueError:
                raise ServiceError("invalid", f"{key} should be a date or time, e.g. 2026-01-01.") from None
        return order_by, where.strip() if where and where.strip() else None, limit, offset, times

    def _explain(
        self, loaded: Loaded, request: MetricFlowQueryRequest
    ) -> tuple[MetricFlowExplainResult, str]:
        """MetricFlow's plan for a request, and its SQL."""
        with self._plan_lock:
            try:
                explained = loaded.engine.explain(request)
                return explained, explained.sql_statement.without_descriptions.sql
            except Exception as e:
                raise ServiceError("invalid", str(e).strip() or type(e).__name__) from e

    def _compile(self, loaded: Loaded, request: MetricFlowQueryRequest) -> str:
        return self._explain(loaded, request)[1]

    def get_metrics_compiled_sql(self, run_id: int, args: dict[str, Any]) -> dict[str, Any]:
        loaded = self.load(run_id)
        request, _, _ = self._request(args)
        sql = self._compile(loaded, request)
        guard.check(sql, loaded.allowed)
        return {"sql": sql}

    def query_metrics(self, run_id: int, args: dict[str, Any], sealed_token: str | None) -> dict[str, Any]:
        loaded = self.load(run_id)
        request, limit, offset = self._request(args, paged=True)
        return self._query(loaded, request, limit, offset, sealed_token)

    def _query(
        self,
        loaded: Loaded,
        request: MetricFlowQueryRequest,
        limit: int,
        offset: int,
        sealed_token: str | None,
    ) -> dict[str, Any]:
        """Run a request with no limit of its own, and return the page of `limit` rows from `offset`, with how many
        rows there are in all.

        Each page runs the query again, so the rows are put in a total order: the one asked for, then every
        group-by, which together name a row. Rows that tie on the order asked for then can't trade places between
        pages."""
        explained, sql = self._explain(loaded, request)
        try:
            guard.check(sql, loaded.allowed)
        except guard.Refused as e:
            raise ServiceError("forbidden", str(e)) from e
        spec = explained.query_spec
        # The columns come in this order (OutputColumnOrderMode.INPUT_ORDER), so they're ordered by position.
        outputs = [*spec.input_spec_order.group_by_item_specs, *spec.input_spec_order.metric_specs]
        keys: list[str] = []
        for o in spec.order_by_specs:
            if o.instance_spec in outputs:
                keys.append(f"{outputs.index(o.instance_spec) + 1}{' desc' if o.descending else ''}")
        asked = {k.split()[0] for k in keys}
        keys += [
            str(i)
            for i in range(1, len(spec.input_spec_order.group_by_item_specs) + 1)
            if str(i) not in asked
        ]
        paged = (
            f"select *, count(*) over () as {TOTAL_COLUMN} from ({sql}) as metric_query"
            + (f" order by {', '.join(keys)}" if keys else "")
            + " limit ? offset ?"
        )
        token = self._open(sealed_token)
        started = time.monotonic()
        columns, rows = self._run(token, paged, limit, [limit, offset])
        # A page past the end has no row to count on; the rows end somewhere before it.
        total = rows[0][-1] if rows else (0 if offset == 0 else None)
        following = offset + len(rows)
        more = total is not None and following < total
        return {
            "columns": columns[:-1],
            "rows": [_jsonable(list(r[:-1])) for r in rows],
            "row_count": len(rows),
            "total_rows": total,
            "offset": offset,
            "next_offset": following if more else None,
            "truncated": more,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    def get_dimension_values(
        self, run_id: int, args: dict[str, Any], sealed_token: str | None
    ) -> dict[str, Any]:
        """The distinct values a dimension takes, or those it takes where the given metrics have data, in order.

        MetricFlow compiles a query grouped by the dimension alone, and the values are read from it, so a value is
        found the same way a query would group by it."""
        loaded = self.load(run_id)
        dimension = args.get("dimension")
        if not isinstance(dimension, str) or not dimension.strip():
            raise ServiceError("invalid", "Name a dimension. get_dimensions shows them.")
        dimension = dimension.strip()
        metrics = _strings(args.get("metrics"), "metrics")
        if metrics:
            self._check_metrics(loaded, metrics)
        search = args.get("search")
        if search is not None and not isinstance(search, str):
            raise ServiceError("invalid", "search should be text.")
        limit = args.get("limit", DEFAULT_VALUES)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_VALUES:
            raise ServiceError("invalid", f"limit should be a whole number from 1 to {MAX_VALUES}.")
        request = MetricFlowQueryRequest.create(metric_names=metrics or None, group_by_names=[dimension])
        sql = self._compile(loaded, request)
        try:
            guard.check(sql, loaded.allowed)
        except guard.Refused as e:
            raise ServiceError("forbidden", str(e)) from e
        # The dimension is the query's first column. The search is a parameter, never part of the SQL.
        values_sql = f"select distinct #1 as value from ({sql}) as dimension_query"
        params: list[Any] = []
        if search and search.strip():
            values_sql += " where contains(lower(cast(#1 as varchar)), lower(?))"
            params.append(search.strip())
        # One more than the limit, to tell whether there were more.
        values_sql += " order by 1 nulls last limit ?"
        params.append(limit + 1)
        token = self._open(sealed_token)
        started = time.monotonic()
        _, rows = self._run(token, values_sql, limit + 1, params)
        return {
            "dimension": dimension,
            "metrics": metrics,
            "values": [_jsonable(r[0]) for r in rows[:limit]],
            "truncated": len(rows) > limit,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    def _open(self, sealed_token: str | None) -> str:
        if self.box is None:
            raise ServiceError(
                "unavailable", "The semantic layer has no key to open query tokens with. Set its private key."
            )
        if not sealed_token:
            raise ServiceError(
                "unavailable",
                "The worker hasn't made a read-only token for this environment's connection yet. Try again in a"
                " minute, or see the project's settings page for why.",
            )
        try:
            return self.box.decrypt(base64.b64decode(sealed_token)).decode()
        except Exception:
            raise ServiceError(
                "unavailable", "The query token couldn't be opened: it was sealed to another key."
            ) from None

    def _connection(self, token: str) -> duckdb.DuckDBPyConnection:
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            found = self._connections.get(key)
            if found is not None:
                self._connections.move_to_end(key)
                return found
        try:
            conn = self.connect(token)
        except duckdb.Error as e:
            raise ServiceError("unavailable", f"Couldn't connect to MotherDuck: {e}") from e
        with self._lock:
            self._connections[key] = conn
            while len(self._connections) > CONNECTIONS_KEPT:
                _, old = self._connections.popitem(last=False)
                old.close()
        return conn

    def _run(
        self, token: str, sql: str, cap: int, params: list[Any] | None = None
    ) -> tuple[list[dict[str, str]], list[tuple]]:
        cursor = self._connection(token).cursor()
        timer = threading.Timer(self.timeout, cursor.interrupt)
        timer.start()
        try:
            cursor.execute(sql, params)
            columns = [{"name": d[0], "type": str(d[1])} for d in cursor.description or []]
            rows = cursor.fetchmany(cap)
        except duckdb.InterruptException:
            raise ServiceError(
                "timeout", f"The query took longer than {int(self.timeout)}s and was stopped."
            ) from None
        except duckdb.Error as e:
            raise ServiceError("invalid", f"MotherDuck couldn't run the query: {e}") from e
        finally:
            timer.cancel()
            cursor.close()
        return columns, rows

    def call(self, op: str, run_id: int, args: dict[str, Any], token: str | None) -> dict[str, Any]:
        match op:
            case "list_metrics":
                return self.list_metrics(run_id, args)
            case "get_dimensions":
                return self.get_dimensions(run_id, args)
            case "get_entities":
                return self.get_entities(run_id, args)
            case "get_metrics_compiled_sql":
                try:
                    return self.get_metrics_compiled_sql(run_id, args)
                except guard.Refused as e:
                    raise ServiceError("forbidden", str(e)) from e
            case "query_metrics":
                return self.query_metrics(run_id, args, token)
            case "get_dimension_values":
                return self.get_dimension_values(run_id, args, token)
            case "list_saved_queries":
                return self.list_saved_queries(run_id, args)
            case "query_saved_query":
                return self.query_saved_query(run_id, args, token)
        raise ServiceError("not_found", f"There's no operation {op}.")
