"""Keeping each run's artifacts and loading its results.

Artifacts live under <artifacts_dir>/runs/<run id>/, holding what the last
step left in target/ (so the manifest is the latest), with each step's own
run_results.json under steps/<position>/. The latest successful run's
directory is what later runs pass to --state.
"""

import json
import shutil
from pathlib import Path

from conducktor.db import Conn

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


def load_results(conn: Conn, run_id: int, run_results: Path, step: int = 1) -> None:
    if not run_results.is_file():
        return
    data = json.loads(run_results.read_text())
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
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            "insert into run_nodes"
            " (run_id, step, unique_id, resource_type, status, execution_time, message, failures)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing",
            rows,
        )
