"""Reading a run's kept artifacts, for the run page's downloads and get_run_artifacts.

The worker keeps them under <artifacts_dir>/runs/<run id>/ (see worker/artifacts.py); the web app mounts that volume
read-only. Everything here only reads, and never follows a path out of the run's own directory.
"""

import json
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

# The JSON artifacts, in the order they're listed; anything else kept (v2's Parquet metadata, each step's
# run_results.json) follows by path.
NAMED = ("manifest.json", "run_results.json", "semantic_manifest.json", "sources.json", "catalog.json")


def run_dir(artifacts_dir: Path, run_id: int) -> Path:
    return artifacts_dir / "runs" / str(run_id)


def listing(artifacts_dir: Path, run_id: int) -> list[dict[str, Any]]:
    """Every file kept for a run: its path within the run's directory, size, and what kind it is."""
    root = run_dir(artifacts_dir, run_id)
    if not root.is_dir():
        return []
    files = [p for p in root.rglob("*") if p.is_file() and not p.is_symlink()]

    def order(p: Path) -> tuple[int, str]:
        rel = p.relative_to(root).as_posix()
        return (NAMED.index(rel) if rel in NAMED else len(NAMED), rel)

    out = []
    for p in sorted(files, key=order):
        rel = p.relative_to(root).as_posix()
        out.append({"path": rel, "bytes": p.stat().st_size, "format": p.suffix.lstrip(".") or "file"})
    return out


def resolve(artifacts_dir: Path, run_id: int, path: str) -> Path | None:
    """The file a listed path names, or None if there's none, or the path leads out of the run's directory."""
    root = run_dir(artifacts_dir, run_id).resolve()
    if not path or path.startswith("/") or "\\" in path:
        return None
    try:
        found = (root / path).resolve()
    except OSError:
        return None
    if not found.is_relative_to(root) or not found.is_file():
        return None
    return found


# Manifests can be tens of megabytes; a few parsed ones are kept, keyed by file and modification time.
_CACHE: OrderedDict[tuple[str, int], dict[str, Any]] = OrderedDict()
_CACHE_SIZE = 4
_LOCK = threading.Lock()


def load_json(path: Path) -> dict[str, Any]:
    key = (str(path), path.stat().st_mtime_ns)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    data = json.loads(path.read_text())
    with _LOCK:
        _CACHE[key] = data
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
    return data


# Where each kind of thing lives in a manifest.
SECTIONS = ("nodes", "sources", "exposures", "metrics", "semantic_models", "saved_queries", "macros")


def find(manifest: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """Manifest entries a name means: a unique id exactly, or else every entry with that name, models first."""
    for section in SECTIONS:
        entry = (manifest.get(section) or {}).get(name)
        if isinstance(entry, dict):
            return [entry | {"unique_id": name}]
    matches = []
    for section in SECTIONS:
        for unique_id, entry in (manifest.get(section) or {}).items():
            if not isinstance(entry, dict):
                continue
            names = {entry.get("name"), entry.get("alias")}
            if entry.get("resource_type") == "source":
                names.add(f"{entry.get('source_name')}.{entry.get('name')}")
            if name in names:
                matches.append(entry | {"unique_id": unique_id})
    kinds = ("model", "seed", "snapshot", "source")
    return sorted(matches, key=lambda e: (e.get("resource_type") not in kinds, e["unique_id"]))


MAX_CODE = 50_000


def _code(text: Any) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    return (
        text if len(text) <= MAX_CODE else f"{text[:MAX_CODE]}\n-- (cut: longer than {MAX_CODE} characters)"
    )


def describe(manifest: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """One manifest entry the way an agent wants it: what it is, where it's defined, its code and its neighbours."""
    unique_id = entry["unique_id"]
    config = entry.get("config") or {}
    depends = entry.get("depends_on") or {}
    children = (manifest.get("child_map") or {}).get(unique_id) or []
    nodes = manifest.get("nodes") or {}
    tests = [c for c in children if c.startswith("test.")]
    relation = entry.get("relation_name")
    if (
        not relation
        and entry.get("database")
        and entry.get("schema")
        and entry.get("resource_type") != "test"
    ):
        relation = f"{entry['database']}.{entry['schema']}.{entry.get('alias') or entry.get('identifier') or entry['name']}"
    columns = [
        {
            "name": c.get("name") or key,
            "type": c.get("data_type"),
            "description": c.get("description") or None,
        }
        for key, c in (entry.get("columns") or {}).items()
        if isinstance(c, dict)
    ]
    return {
        "unique_id": unique_id,
        "name": entry.get("name"),
        "type": entry.get("resource_type") or unique_id.split(".", 1)[0],
        "description": entry.get("description") or None,
        "file": entry.get("original_file_path"),
        "materialized": config.get("materialized"),
        "relation": relation.replace('"', "") if isinstance(relation, str) else None,
        "depends_on": list(depends.get("nodes") or []),
        "macros": list(depends.get("macros") or []),
        "referenced_by": [c for c in children if not c.startswith("test.")],
        "tests": [
            {"unique_id": t, "name": (nodes.get(t) or {}).get("name") or t.split(".")[-1]} for t in tests
        ],
        "columns": columns,
        "raw_code": _code(entry.get("raw_code") or entry.get("macro_sql")),
        "compiled_code": _code(entry.get("compiled_code")),
    }
