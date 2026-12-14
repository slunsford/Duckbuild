"""The names a dbt command can select by, read from a manifest for the palette to complete (static/js/dbt-complete.js)."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from duckbuild import run_artifacts
from duckbuild.db import Conn

SELECTED = ("model", "seed", "snapshot")


def for_environment(conn: Conn, artifacts_dir: Path, environment_id: int) -> dict[str, Any]:
    """An environment's names, from the run its docs were last built from, which may be newer than its last whole
    build, or else that build's. Empty before either."""
    rows = conn.execute(
        "select run_id from ("
        " select run_id, 1 as place from docs_sites where environment_id = %(id)s and pr_number is null"
        " union all select run_id, 2 from environment_state where environment_id = %(id)s) r"
        " where run_id is not null order by place",
        {"id": environment_id},
    ).fetchall()
    for row in rows:
        manifest = run_artifacts.run_dir(artifacts_dir, row["run_id"]) / "manifest.json"
        try:
            return _read(manifest, manifest.stat().st_mtime_ns)
        except OSError, ValueError:
            continue
    return {}


@lru_cache(maxsize=16)
def _read(manifest: Path, _written: int) -> dict[str, Any]:
    return names(json.loads(manifest.read_text()))


def names(manifest: dict[str, Any]) -> dict[str, Any]:
    """Each node as its name, kind, dotted path and file. The project's own nodes are selected by their folders without
    its name (`staging.hubspot`), and a package's with the package's. Only the project's own files have a path that
    selects them."""
    project = manifest.get("metadata", {}).get("project_name")
    nodes: list[dict[str, str]] = []
    tags: set[str] = set()
    materialized: set[str] = set()
    for node in manifest.get("nodes", {}).values():
        kind = node.get("resource_type")
        file = node.get("original_file_path") or ""
        tags.update(node.get("tags") or [])
        # A test written as a query of its own has a name someone chose; the rest are named by dbt.
        if kind not in SELECTED and not (kind == "test" and file.endswith(".sql")):
            continue
        fqn = node.get("fqn") or []
        own = node.get("package_name") == project
        if kind != "test" and (how := (node.get("config") or {}).get("materialized")):
            materialized.add(how)
        nodes.append(
            {
                "name": node["name"],
                "kind": kind,
                "fqn": ".".join(fqn[1:] if own else fqn),
                "path": file if own else "",
            }
        )
    sources = manifest.get("sources", {}).values()
    for source in sources:
        tags.update(source.get("tags") or [])

    def named(key: str) -> list[str]:
        return sorted({item["name"] for item in manifest.get(key, {}).values()})

    return {
        "nodes": sorted(nodes, key=lambda n: n["name"]),
        "sources": sorted(f"{s['source_name']}.{s['name']}" for s in sources),
        "tags": sorted(tags),
        "materialized": sorted(materialized),
        "groups": named("groups"),
        "exposures": named("exposures"),
        "metrics": named("metrics"),
        "selectors": sorted(manifest.get("selectors") or {}),
        "packages": sorted({n["package_name"] for n in manifest.get("nodes", {}).values()}),
        "macros": sorted(
            m["name"] for m in manifest.get("macros", {}).values() if m.get("package_name") == project
        ),
    }
