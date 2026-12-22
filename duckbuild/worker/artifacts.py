"""Keeping each run's artifacts and loading its results.

Artifacts live under <artifacts_dir>/runs/<run id>/, holding what the last
step left in target/ (so the manifest is the latest), with each step's own
run_results.json under steps/<position>/. The latest successful run's
directory is what later runs pass to --state.
"""

import json
import shutil
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from duckbuild.db import Conn

ARTIFACT_FILES = (
    "manifest.json",
    "run_results.json",
    "semantic_manifest.json",
    "sources.json",
    "catalog.json",
)


def run_artifacts_dir(artifacts_dir: Path, run_id: int) -> Path:
    return artifacts_dir / "runs" / str(run_id)


def collect(target_dir: Path, dest: Path, step: int = 1, project: bool = True) -> list[str]:
    """Copy dbt's artifacts, including v2's Parquet metadata, from target/. Returns what was kept.

    With `project` false, for a step whose manifest has more in it than the project, an earlier step's stays."""
    kept: list[str] = []
    if not target_dir.is_dir():
        return kept
    dest.mkdir(parents=True, exist_ok=True)
    if (target_dir / "run_results.json").is_file():
        (dest / "steps" / str(step)).mkdir(parents=True, exist_ok=True)
        shutil.copy2(target_dir / "run_results.json", dest / "steps" / str(step) / "run_results.json")
    for name in ARTIFACT_FILES:
        if (target_dir / name).is_file() and (project or not (dest / name).exists()):
            shutil.copy2(target_dir / name, dest / name)
            kept.append(name)
    for parquet in sorted(target_dir.rglob("*.parquet")):
        relative = parquet.relative_to(target_dir)
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(parquet, dest / relative)
        kept.append(str(relative))
    return kept


def unfinished(source: Path, step: int) -> bool:
    """Whether a run kept what `dbt retry` needs of a step: its manifest, and results with something left to run."""
    try:
        results = json.loads((source / "steps" / str(step) / "run_results.json").read_text())["results"]
    except OSError, ValueError, KeyError:
        return False
    return (source / "manifest.json").is_file() and any(r.get("status") not in FINISHED for r in results)


# SQL is kept for tests (it is the check) and for anything that didn't pass, where it is what you'd read first.
GOOD = {"success", "pass", "skipped", "no-op"}
# A warning isn't a failure either.
FINISHED = GOOD - {"skipped"} | {"warn"}
MAX_SQL = 20_000


def _tidy_sql(sql: str | None) -> str | None:
    """dbt's compiled SQL has runs of blank lines and indentation from its templates; drop both."""
    if not sql or not sql.strip():
        return None
    lines = textwrap.dedent(sql).strip().splitlines()
    out: list[str] = []
    for line in (line.rstrip() for line in lines):
        if line or (out and out[-1]):
            out.append(line)
    text = "\n".join(out)
    return text if len(text) <= MAX_SQL else f"{text[:MAX_SQL]}\n-- (cut: longer than {MAX_SQL} characters)"


def _moment(value: Any) -> datetime | None:
    """A time dbt wrote, such as "2026-12-16T08:26:02.243Z"; None for "" or anything else."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except AttributeError, ValueError:
        return None


def _span(timing: list[dict[str, Any]] | None) -> tuple[datetime | None, datetime | None]:
    """When a result's work started and finished, from its run_results timing."""
    starts = [m for t in timing or [] if (m := _moment(t.get("started_at")))]
    ends = [m for t in timing or [] if (m := _moment(t.get("completed_at")))]
    return (min(starts) if starts else None, max(ends) if ends else None)


def _seconds(timing: list[dict[str, Any]] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for step in timing or []:
        try:
            start = datetime.fromisoformat(step["started_at"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(step["completed_at"].replace("Z", "+00:00"))
        except KeyError, ValueError, AttributeError:
            continue
        out[step["name"]] = round((end - start).total_seconds(), 2)
    return out


def node_detail(result: dict[str, Any], node: dict[str, Any] | None) -> dict[str, Any]:
    """The facts behind one result, from its run_results entry and its manifest node. Small and JSON-safe."""
    detail: dict[str, Any] = {}
    config = (node or {}).get("config") or {}
    status = str(result.get("status", ""))
    if node:
        detail["file"] = node.get("original_file_path")
        if node.get("resource_type") == "test":
            meta = node.get("test_metadata") or {}
            kwargs = meta.get("kwargs") or {}
            test = {
                "kind": meta.get("name") or "singular",
                "namespace": meta.get("namespace"),
                "column": node.get("column_name"),
                "on": node.get("attached_node"),
                "severity": config.get("severity"),
                "warn_if": config.get("warn_if"),
                "error_if": config.get("error_if"),
                "where": config.get("where"),
                "limit": config.get("limit"),
                "values": kwargs.get("values"),
                "to": kwargs.get("to"),
                "field": kwargs.get("field"),
            }
            detail["test"] = {k: v for k, v in test.items() if v is not None}
        else:
            detail["materialized"] = config.get("materialized")
            detail["description"] = node.get("description") or None
            detail["depends_on"] = ((node.get("depends_on") or {}).get("nodes") or [])[:12]
    relation = result.get("relation_name") or (
        f"{node['database']}.{node['schema']}.{node.get('alias') or node['name']}"
        if node and node.get("database") and node.get("schema") and node.get("resource_type") != "test"
        else None
    )
    if relation:
        detail["relation"] = relation.replace('"', "")
    # Rows aren't dbt's: its DuckDB adapter reports none for a model, so the worker counts each table it built.
    if timing := _seconds(result.get("timing")):
        detail["timing"] = timing
    keep_sql = (node or {}).get("resource_type") == "test" or status not in GOOD
    if keep_sql and (sql := _tidy_sql(result.get("compiled_code") or (node or {}).get("compiled_code"))):
        detail["sql"] = sql
    return {k: v for k, v in detail.items() if v not in (None, "", [])}


def load_results(
    conn: Conn, run_id: int, run_results: Path, step: int = 1, manifest: Path | None = None
) -> None:
    if not run_results.is_file():
        return
    data = json.loads(run_results.read_text())
    nodes: dict[str, Any] = {}
    if manifest is not None and manifest.is_file():
        nodes = json.loads(manifest.read_text()).get("nodes", {})
    rows = []
    for result in data.get("results", []):
        unique_id = result.get("unique_id", "")
        started, finished = _span(result.get("timing"))
        rows.append(
            (
                run_id,
                step,
                unique_id,
                unique_id.split(".", 1)[0] or "unknown",
                str(result.get("status", "unknown")),
                result.get("execution_time"),
                result.get("message"),
                result.get("failures"),
                Jsonb(node_detail(result, nodes.get(unique_id))),
                started,
                finished,
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            "insert into run_nodes"
            " (run_id, step, unique_id, resource_type, status, execution_time, message, failures, detail,"
            " started_at, finished_at)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            # Replaces what the live feed recorded mid-step with dbt's full result. The feed's times stay: they're
            # the same clock as the other nodes', where run_results' are measured a little differently.
            " on conflict (run_id, step, unique_id) do update set resource_type = excluded.resource_type,"
            " status = excluded.status, execution_time = excluded.execution_time, message = excluded.message,"
            " failures = excluded.failures, detail = excluded.detail,"
            " started_at = coalesce(run_nodes.started_at, excluded.started_at),"
            " finished_at = coalesce(run_nodes.finished_at, excluded.finished_at)",
            rows,
        )


class NodeFeed:
    """Records each node's result as dbt finishes it, so the run page fills in while a step runs.

    dbt writes a JSON log file beside its console output (DBT_LOG_FORMAT_FILE=json); each NodeFinished event
    carries a node's status, time, failing count and when it started and finished, each NodeStart when one starts
    (for the timeline, while it runs), and each LogStartLine how many nodes the step runs. Messages and details come from run_results.json once the
    step ends, which `load_results` writes over these rows. A step that's killed keeps what finished.
    """

    INTERVAL = 1.0

    def __init__(self, conn: Conn, run_id: int, step: int, log_file: Path):
        self.conn = conn
        self.run_id = run_id
        self.step = step
        self.log_file = log_file
        self.offset = 0
        self.polled_at = 0.0
        self.total = 0

    def poll(self, final: bool = False) -> None:
        now = time.monotonic()
        if not final and now - self.polled_at < self.INTERVAL:
            return
        self.polled_at = now
        try:
            with self.log_file.open("rb") as f:
                f.seek(self.offset)
                chunk = f.read()
        except OSError:
            return
        # Only whole lines; a partly written one waits for the next poll.
        end = chunk.rfind(b"\n") + 1
        if not end:
            return
        self.offset += end
        rows = []
        starts = []
        total = self.total
        for raw in chunk[:end].splitlines():
            if (
                b'"NodeFinished"' not in raw
                and b'"NodeStart"' not in raw
                and (total or b'"LogStartLine"' not in raw)
            ):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            name = (event.get("info") or {}).get("name")
            data = event.get("data") or {}
            if name == "LogStartLine":
                # 0 for an ephemeral model, which dbt leaves out of its count.
                total = total or data.get("total") or 0
            node = data.get("node_info") or {}
            if name == "NodeStart":
                if (unique_id := node.get("unique_id")) and (started := _moment(node.get("node_started_at"))):
                    starts.append(
                        (
                            self.run_id,
                            self.step,
                            unique_id,
                            node.get("resource_type") or unique_id.split(".", 1)[0] or "unknown",
                            started,
                        )
                    )
                continue
            if name != "NodeFinished":
                continue
            result = data.get("run_result") or {}
            unique_id = node.get("unique_id")
            status = result.get("status") or node.get("node_status")
            if not unique_id or not status:
                continue
            failures = result.get("num_failures")
            rows.append(
                (
                    self.run_id,
                    self.step,
                    unique_id,
                    node.get("resource_type") or unique_id.split(".", 1)[0] or "unknown",
                    str(status),
                    result.get("execution_time"),
                    failures if isinstance(failures, int) else None,
                    _moment(node.get("node_started_at")),
                    _moment(node.get("node_finished_at")),
                )
            )
        if total != self.total:
            self.total = total
            self.conn.execute(
                "update run_steps set node_total = %s where run_id = %s and position = %s",
                (total, self.run_id, self.step),
            )
        with self.conn.cursor() as cur:
            if starts:
                cur.executemany(
                    "insert into run_node_starts (run_id, step, unique_id, resource_type, started_at)"
                    " values (%s, %s, %s, %s, %s) on conflict (run_id, step, unique_id) do nothing",
                    starts,
                )
            if rows:
                cur.executemany(
                    "insert into run_nodes (run_id, step, unique_id, resource_type, status, execution_time, failures,"
                    " started_at, finished_at)"
                    " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    " on conflict (run_id, step, unique_id) do update set status = excluded.status,"
                    " execution_time = excluded.execution_time, failures = excluded.failures,"
                    " started_at = excluded.started_at, finished_at = excluded.finished_at",
                    rows,
                )
