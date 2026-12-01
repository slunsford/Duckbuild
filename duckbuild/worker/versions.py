"""Choosing the dbt binary for a run.

DuckDB comes inside the dbt binary, so the dbt version decides the DuckDB
version. MotherDuck accepts clients up to its latest supported DuckDB version
(and blocks versions past their end of life itself), so a binary bundling an
older DuckDB is fine and only a newer one is refused.
"""

import json
import re
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from duckbuild.worker.errors import RunError

_CACHE_SECONDS = 600
_cache: dict[str, tuple[float, str]] = {}
# Bundled DuckDB version per binary, keyed by path and file identity so a reinstall is probed again.
_bundled: dict[tuple[str, int, int], str] = {}

PROBE_PROFILE = (
    'probe:\n  target: memory\n  outputs:\n    memory:\n      type: duckdb\n      path: ":memory:"\n'
)
PROBE_PROJECT = 'name: probe\nversion: "1.0"\nprofile: probe\n'


def supported_duckdb_version(url: str) -> str:
    """MotherDuck's latest supported DuckDB version, cached for a few minutes."""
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


def version_key(version: str) -> tuple[tuple[int, ...], bool]:
    """Sort key: numeric parts, then a release after its prereleases (2.0.0 > 2.0.0-rc1)."""
    match = re.match(r"v?(\d+(?:\.\d+)*)(.*)", version)
    if not match:
        return ((), False)
    return (tuple(int(p) for p in match[1].split(".")), match[2] == "")


def bundled_duckdb(binary: Path) -> str:
    """Ask a dbt binary which DuckDB it bundles, with an in-memory DuckDB and no credentials."""
    binary = binary.resolve()  # The probe runs in a temporary directory, so a relative path wouldn't resolve.
    stat = binary.stat()
    key = (str(binary), stat.st_mtime_ns, stat.st_size)
    if key in _bundled:
        return _bundled[key]
    with tempfile.TemporaryDirectory(prefix="duckbuild-probe-") as tmp:
        Path(tmp, "dbt_project.yml").write_text(PROBE_PROJECT)
        Path(tmp, "profiles.yml").write_text(PROBE_PROFILE)
        try:
            result = subprocess.run(
                [
                    str(binary),
                    "show",
                    "--inline",
                    "select version() as v",
                    "--output",
                    "json",
                    "--quiet",
                    "--project-dir",
                    tmp,
                    "--profiles-dir",
                    tmp,
                ],
                cwd=tmp,
                env={"HOME": tmp, "PATH": "/usr/local/bin:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RunError(f"Couldn't ask {binary} which DuckDB it bundles: {e}") from e
    version = _parse_probe(result.stdout)
    if result.returncode != 0 or version is None:
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["no output"]
        raise RunError(f"Couldn't ask {binary} which DuckDB it bundles: {detail[0]}")
    _bundled[key] = version
    return version


def _parse_probe(stdout: str) -> str | None:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("["):
            try:
                rows = json.loads(line)
                return str(rows[0]["v"]).removeprefix("v")
            except ValueError, LookupError, TypeError:
                return None
    return None


@dataclass(frozen=True)
class Choice:
    dbt_version: str
    binary: Path
    duckdb_version: str
    pinned: bool


def check_supported(version: str, duckdb: str, supported: str | None, pinned: bool) -> None:
    if supported and version_key(duckdb) > version_key(supported):
        fix = "Pin an older dbt, or clear the pin to use the instance's." if pinned else "Pin an older dbt."
        raise RunError(
            f"dbt {version} bundles DuckDB {duckdb}, newer than MotherDuck supports ({supported}). {fix}"
        )
