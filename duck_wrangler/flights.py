"""Flights in a repository, and how they compare with what's deployed in MotherDuck.

A flights environment deploys every directory under its flights directory that has a flight.metadata.json,
in the layout the motherduck CLI reads: main.py, an optional requirements.txt and chart.mmd, and the metadata
file. The repository decides what it states. A field the metadata leaves out keeps whatever MotherDuck has, so
a flight's settings can still be changed there. Schedules don't come from the repository at all: pushing a
cron in a manifest would arm it the moment it deploys.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

METADATA = "flight.metadata.json"
# Flight source and requirements limits, from MotherDuck.
MAX_SOURCE = 200 * 1024
MAX_REQUIREMENTS = 20 * 1024
MAX_CHART = 64 * 1024
INSTANCE_TYPES = ("F4", "F16", "F32")
# Keys the metadata may have that Duck Wrangler leaves alone: the CLI's own bookkeeping, and the schedule.
IGNORED = {"id", "version", "flight_id"}
SCHEDULE_KEYS = {"schedule", "schedule_cron", "cron"}
# What's left of a long log once a run has finished.
LOG_LINES = 2000

FINISHED = ("succeeded", "failed", "interrupted", "cancelled", "error")
FAILING = ("failed", "interrupted")
ACTIVE = ("requested", "pending", "running")


@dataclass
class Flight:
    """One flight as the repository describes it. None means the repository doesn't say."""

    name: str
    path: str
    source_code: str
    requirements_txt: str = ""
    chart: str = ""
    config: dict[str, str] | None = None
    max_runtime_sec: int | None = None
    instance_type: str | None = None
    access_token_name: str | None = None
    flight_secret_names: list[str] | None = None
    notes: list[str] = field(default_factory=list)


def scan(checkout: Path, flights_dir: str) -> tuple[list[Flight], list[str]]:
    """The flights under `flights_dir`, and a problem for each directory that couldn't be read as one."""
    root = (checkout / flights_dir).resolve()
    if not root.is_relative_to(checkout.resolve()):
        return [], [f"The flights directory {flights_dir} must be inside the repository."]
    if not root.is_dir():
        return [], []
    found: list[Flight] = []
    problems: list[str] = []
    names: dict[str, str] = {}
    for meta in sorted(root.glob(f"*/{METADATA}")):
        directory = meta.parent
        path = directory.relative_to(checkout.resolve()).as_posix()
        try:
            flight = read(directory, path)
        except ValueError as e:
            problems.append(f"{path}: {e}")
            continue
        if flight.name in names:
            problems.append(f"{path}: {names[flight.name]} already has the name {flight.name}.")
            continue
        names[flight.name] = path
        found.append(flight)
    return found, problems


def read(directory: Path, path: str) -> Flight:
    try:
        meta = json.loads((directory / METADATA).read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"{METADATA} isn't valid JSON ({e}).") from None
    if not isinstance(meta, dict):
        raise ValueError(f"{METADATA} must be a JSON object.")
    source = _text(directory / "main.py", "main.py", MAX_SOURCE)
    if source is None:
        raise ValueError("There's no main.py.")
    name = meta.get("name", directory.name)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty string.")
    flight = Flight(
        name=name.strip(),
        path=path,
        source_code=source,
        requirements_txt=_text(directory / "requirements.txt", "requirements.txt", MAX_REQUIREMENTS) or "",
        chart=(_text(directory / "chart.mmd", "chart.mmd", MAX_CHART) or "").strip(),
    )
    if "config" in meta:
        config = meta["config"]
        if not isinstance(config, dict) or not all(isinstance(k, str) for k in config):
            raise ValueError("config must be an object of names to values.")
        flight.config = {k: v if isinstance(v, str) else json.dumps(v) for k, v in config.items()}
    if "max_runtime_sec" in meta:
        value = meta["max_runtime_sec"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("max_runtime_sec must be a whole number of seconds, 0 for no limit.")
        flight.max_runtime_sec = value
    if "instance_type" in meta:
        if meta["instance_type"] not in INSTANCE_TYPES:
            raise ValueError(f"instance_type must be one of {', '.join(INSTANCE_TYPES)}.")
        flight.instance_type = meta["instance_type"]
    if "access_token_name" in meta:
        if not isinstance(meta["access_token_name"], str):
            raise ValueError("access_token_name must be a string.")
        flight.access_token_name = meta["access_token_name"]
    secrets = meta.get("flight_secret_names", meta.get("secret_names"))
    if secrets is not None:
        if not isinstance(secrets, list) or not all(isinstance(s, str) for s in secrets):
            raise ValueError("flight_secret_names must be a list of secret names.")
        flight.flight_secret_names = list(secrets)
    if SCHEDULE_KEYS & meta.keys():
        flight.notes.append(
            "Left its schedule alone: Duck Wrangler doesn't deploy schedules from the repository."
        )
    known = (
        IGNORED
        | SCHEDULE_KEYS
        | {
            "name",
            "config",
            "max_runtime_sec",
            "instance_type",
            "access_token_name",
            "flight_secret_names",
            "secret_names",
        }
    )
    unknown = sorted(meta.keys() - known)
    if unknown:
        flight.notes.append(f"Ignored {', '.join(unknown)} in {METADATA}.")
    return flight


def _text(path: Path, label: str, limit: int) -> str | None:
    if not path.is_file():
        return None
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError(f"{label} is {len(data) // 1024} KB; MotherDuck takes up to {limit // 1024} KB.")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise ValueError(f"{label} isn't UTF-8 text.") from None


def changes(flight: Flight, current: dict[str, Any] | None) -> dict[str, Any]:
    """What to send MotherDuck so the deployed flight matches the repository. Empty when it already does.

    `current` is the deployed version's fields; None for a flight that doesn't exist yet, which sends
    everything the repository states.
    """
    current = current or {}
    wanted: dict[str, Any] = {
        "source_code": flight.source_code,
        "requirements_txt": flight.requirements_txt,
        "chart": flight.chart,
    }
    for key in ("config", "max_runtime_sec", "instance_type", "access_token_name", "flight_secret_names"):
        if getattr(flight, key) is not None:
            wanted[key] = getattr(flight, key)
    have = {
        "source_code": current.get("source_code") or "",
        "requirements_txt": current.get("requirements_txt") or "",
        "chart": ((current.get("metadata") or {}).get("chart") or "").strip(),
        "config": dict(current.get("config") or {}),
        "max_runtime_sec": current.get("max_runtime_sec"),
        "instance_type": current.get("instance_type"),
        "access_token_name": current.get("access_token_name"),
        "flight_secret_names": list(current.get("flight_secret_names") or []),
    }
    if not current:
        # A new flight: an empty requirements file or chart is the same as none.
        return {k: v for k, v in wanted.items() if v not in ("", None)}
    return {k: v for k, v in wanted.items() if _normal(k, v) != _normal(k, have[k])}


def _normal(key: str, value: Any) -> Any:
    if key in ("source_code", "requirements_txt"):
        return (value or "").replace("\r\n", "\n").rstrip("\n")
    if key == "flight_secret_names":
        return sorted(value or [])
    return value


# What each field is called in the log.
FIELD_NAMES = {
    "source_code": "main.py",
    "requirements_txt": "requirements.txt",
    "chart": "chart.mmd",
    "config": "config",
    "max_runtime_sec": "max_runtime_sec",
    "instance_type": "instance_type",
    "access_token_name": "access_token_name",
    "flight_secret_names": "flight_secret_names",
}


def describe(changed: dict[str, Any]) -> str:
    return ", ".join(FIELD_NAMES[k] for k in changed)


def run_status(status: str | None, exit_code: int | None) -> str:
    """A MotherDuck run status as Duck Wrangler shows it. A failure with no exit code is an interruption."""
    plain = re.sub(r"^RUN_STATUS_", "", status or "").lower()
    if plain == "failed" and exit_code is None:
        return "interrupted"
    return plain if plain in ("pending", "running", "succeeded", "failed", "cancelled") else "pending"


def snapshot_name(run_id: int) -> str:
    return f"duck_wrangler_deploy_{run_id}"


# A run's @flight-run progress lines: `@flight-run <node> <running|ok|failed|skipped> [key=value ...]`.
PROGRESS = re.compile(r"^\s*@flight-run\s+(\S+)\s+(running|ok|failed|skipped)\b(.*)$")
FIELD = re.compile(r"""(\w+)=(?:"([^"]*)"|'([^']*)'|(\S+))""")


def progress(log: str | None) -> list[dict[str, Any]]:
    """The steps a run reported, in the order they first appeared, each with its last status and what it said:
    rows, an error, the tables it wrote (effects) and, from ts=, when it started and ended. The run's own
    @flight line isn't a step."""
    steps: dict[str, dict[str, Any]] = {}
    for line in (log or "").splitlines():
        match = PROGRESS.match(line)
        if not match or match.group(1) == "@flight":
            continue
        node, status, rest = match.groups()
        step = steps.setdefault(
            node,
            {
                "node": node,
                "status": status,
                "rows": None,
                "error": None,
                "effects": [],
                "started": None,
                "ended": None,
            },
        )
        step["status"] = status
        for found in FIELD.finditer(rest):
            key, value = found.group(1), next(g for g in found.groups()[1:] if g is not None)
            if key == "rows":
                step["rows"] = value
            elif key == "error":
                step["error"] = value
            elif key == "effect":
                step["effects"] += [e.strip().removeprefix("table:") for e in value.split(",") if e.strip()]
            elif key == "ts":
                try:
                    moment = datetime.fromisoformat(value)
                except ValueError:
                    continue
                if status == "running":
                    step["started"] = moment
                else:
                    step["ended"] = moment
    for step in steps.values():
        step["seconds"] = (
            (step["ended"] - step["started"]).total_seconds()
            if step["started"] and step["ended"] and step["started"].tzinfo == step["ended"].tzinfo
            else None
        )
    return list(steps.values())
