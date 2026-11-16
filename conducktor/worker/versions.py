"""Checking an environment's pinned versions before a run starts."""

import time
import urllib.request
from pathlib import Path

from conducktor.worker.errors import RunError

_CACHE_SECONDS = 600
_cache: dict[str, tuple[float, str]] = {}


def supported_duckdb_version(url: str) -> str:
    """MotherDuck's supported DuckDB version, cached for a few minutes."""
    cached = _cache.get(url)
    if cached and time.monotonic() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            version = response.read().decode().strip().removeprefix("v")
    except OSError as e:
        raise RunError(f"Couldn't check MotherDuck's supported DuckDB version: {e}") from e
    _cache[url] = (time.monotonic(), version)
    return version


def check_duckdb(pinned: str | None, supported: str) -> None:
    if not pinned:
        raise RunError("Pin the environment's DuckDB version before running against MotherDuck.")
    if pinned.removeprefix("v") != supported:
        raise RunError(
            f"The environment pins DuckDB {pinned}, but MotherDuck supports {supported}. "
            "Update the environment's dbt and DuckDB versions together."
        )


def dbt_binary(dbt_dir: Path, version: str | None) -> Path:
    if not version:
        raise RunError("Pin the environment's dbt version.")
    path = dbt_dir / version / "dbt"
    if not path.is_file():
        raise RunError(f"dbt {version} isn't installed: expected {path}.")
    return path
