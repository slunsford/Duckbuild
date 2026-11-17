"""Keeping each run's artifacts and loading its results.

Artifacts live under <artifacts_dir>/runs/<run id>/, holding what the last
step left in target/ (so the manifest is the latest), with each step's own
run_results.json under steps/<position>/. The latest successful run's
directory is what later runs pass to --state.
"""

import json
import shutil
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from duck_wrangler.db import Conn

ARTIFACT_FILES = (
    "manifest.json",
    "run_results.json",
    "semantic_manifest.json",
    "sources.json",
    "catalog.json",
)


def run_artifacts_dir(artifacts_dir: Path, run_id: int) -> Path:
    return artifacts_dir / "runs" / str(run_id)


def collect(target_dir: Path, dest: Path, step: int = 1) -> list[str]:
    """Copy dbt's artifacts, including v2's Parquet metadata, from target/. Returns what was kept."""
    kept: list[str] = []
    if not target_dir.is_dir():
        return kept
    dest.mkdir(parents=True, exist_ok=True)
    if (target_dir / "run_results.json").is_file():
        (dest / "steps" / str(step)).mkdir(parents=True, exist_ok=True)
        shutil.copy2(target_dir / "run_results.json", dest / "steps" / str(step) / "run_results.json")
    for name in ARTIFACT_FILES:
        if (target_dir / name).is_file():
            shutil.copy2(target_dir / name, dest / name)
            kept.append(name)
    for parquet in sorted(target_dir.rglob("*.parquet")):
        relative = parquet.relative_to(target_dir)
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(parquet, dest / relative)
        kept.append(str(relative))
    return kept


# SQL is kept for tests (it is the check) and for anything that didn't pass, where it is what you'd read first.
GOOD = {"success", "pass", "skipped", "no-op"}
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
    rows = (result.get("adapter_response") or {}).get("rows_affected")
    if (
        isinstance(rows, int)
        and rows >= 0
        and status == "success"
        and (node or {}).get("resource_type") != "test"
    ):
        detail["rows"] = rows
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
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            "insert into run_nodes"
            " (run_id, step, unique_id, resource_type, status, execution_time, message, failures, detail)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " on conflict (run_id, step, unique_id) do update set detail = excluded.detail",
            rows,
        )
