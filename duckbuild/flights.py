"""Flights in a repository, and how they compare with what's deployed in MotherDuck.

A flights environment deploys every directory under its flights directory that has a flight.metadata.json,
in the layout the motherduck CLI reads: main.py, an optional requirements.txt and chart.mmd, and the metadata
file. The repository decides what it states. A field the metadata leaves out keeps whatever MotherDuck has, so
a flight's settings can still be changed there. Schedules don't come from the repository at all: pushing a
cron in a manifest would arm it the moment it deploys.

Three keys are the repository's own, since MotherDuck has no field for them: run_grantees (who may run the flight
besides its owner, as role:<name>, user:<name> or organization), run_on_deploy and run_on_pull_request (whether a
deploy or a pull request's check runs a changed flight once, true unless set false).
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
# Keys the metadata may have that Duckbuild leaves alone: the CLI's own bookkeeping, and the schedule.
IGNORED = {"id", "version", "flight_id"}
SCHEDULE_KEYS = {"schedule", "schedule_cron", "cron"}
# Who a flight's Run grant goes to: a role or user by a plain name, or the whole organization.
GRANTEE = re.compile(r"^(role|user):([A-Za-z_][A-Za-z0-9_]*)$")
# What a deploy names its restore points: duckbuild_deploy_<run>.
SNAPSHOT_PREFIX = "duckbuild_deploy_"
# A pull request's flights in MotherDuck are named after it, so they can't be mistaken for the real ones.
PR_PREFIX = "pr-{number}-"
# Config a pull request's run of a flight gets, so a flight can cut its work down when it's only being checked.
PR_CONFIG = "DUCKBUILD_PULL_REQUEST"
# What's left of a long log once a run has finished.
LOG_LINES = 2000
# The MotherDuck app's page for a flight, or one of its runs. The part before the id is only a label for people,
# so the CLI's own links use "flight", and so do these.
APP_URL = "https://app.motherduck.com/flights/flight-{id}"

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
    # Who may run it besides its owner, as (kind, name), with ("organization", "") for everyone in it.
    run_grantees: list[tuple[str, str]] | None = None
    run_on_deploy: bool = True
    run_on_pull_request: bool = True
    notes: list[str] = field(default_factory=list)


GUIDE = Path(__file__).with_name("flights_guide.md")


def guide() -> str:
    """What Duckbuild reads from a flight, as Markdown: for agents through the API, and linked from the README."""
    return GUIDE.read_text()


def app_url(flight_id: Any, run_number: int | None = None) -> str:
    url = APP_URL.format(id=flight_id)
    return f"{url}/runs/{run_number}" if run_number else url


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
    if "run_grantees" in meta:
        flight.run_grantees = grantees(meta["run_grantees"])
    for key in ("run_on_deploy", "run_on_pull_request"):
        if key in meta:
            if not isinstance(meta[key], bool):
                raise ValueError(f"{key} must be true or false.")
            setattr(flight, key, meta[key])
    if SCHEDULE_KEYS & meta.keys():
        flight.notes.append(
            "Left its schedule alone: Duckbuild doesn't deploy schedules from the repository."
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
            "run_grantees",
            "run_on_deploy",
            "run_on_pull_request",
        }
    )
    unknown = sorted(meta.keys() - known)
    if unknown:
        flight.notes.append(f"Ignored {', '.join(unknown)} in {METADATA}.")
    return flight


def grantees(value: Any) -> list[tuple[str, str]]:
    """run_grantees as (kind, name): role:<name>, user:<name> or organization, each once."""
    if not isinstance(value, list):
        raise ValueError('run_grantees must be a list such as ["role:builder"].')
    out: list[tuple[str, str]] = []
    for entry in value:
        if entry == "organization":
            grantee = ("organization", "")
        else:
            match = GRANTEE.match(entry) if isinstance(entry, str) else None
            if not match:
                raise ValueError(
                    f"run_grantees has {entry!r}, which isn't role:<name>, user:<name> or organization."
                )
            grantee = (match.group(1), match.group(2).lower())
        if grantee in out:
            raise ValueError(f"run_grantees lists {entry} twice.")
        out.append(grantee)
    return out


def grantee_words(grantee: tuple[str, str]) -> str:
    return "organization" if grantee[0] == "organization" else f"{grantee[0]}:{grantee[1]}"


def grant_changes(
    wanted: list[tuple[str, str]], current: list[dict[str, Any]]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    """What turns a flight's Run grants, as MD_LIST_FLIGHT_GRANTEES lists them, into the repository's: (grant,
    revoke, left alone). A grant Duckbuild can't write as a plain statement, such as a name that needs quoting, is
    left for a person, and never revoked by guess."""
    have: set[tuple[str, str]] = set()
    odd: list[str] = []
    for row in current:
        if (row.get("privilege") or "run").lower() != "run":
            continue
        kind = (row.get("grantee_type") or "").lower()
        name = str(row.get("grantee_name") or "")
        if kind == "organization":
            have.add(("organization", ""))
        elif kind in ("role", "user") and GRANTEE.match(f"{kind}:{name}"):
            have.add((kind, name.lower()))
        else:
            odd.append(f"{kind or 'grantee'} {name}".strip())
    return (
        [g for g in wanted if g not in have],
        sorted(have - set(wanted)),
        odd,
    )


def config_for(
    flight: Flight, overrides: dict[str, str], database_key: str | None, database: str
) -> dict[str, str] | None:
    """The config a flight is deployed with: its own, then the environment's overrides, then the database key set
    to the environment's database. None when none of them says anything, which keeps MotherDuck's."""
    if flight.config is None and not overrides and not database_key:
        return None
    config = {**(flight.config or {}), **overrides}
    if database_key:
        config[database_key] = database
    return config


def config_changes(old: dict[str, str] | None, new: dict[str, str]) -> list[dict[str, str | None]]:
    """Each config key that differs: {key, old, new}, with None for a key that's added or taken away."""
    old = old or {}
    return [
        {"key": k, "old": old.get(k), "new": new.get(k)}
        for k in sorted(old.keys() | new.keys())
        if old.get(k) != new.get(k)
    ]


def change_words(entry: dict[str, Any]) -> str:
    """One flight's planned change as the log, check run and comment say it."""
    if entry["change"] == "refused":
        return f"Can't be deployed: {entry['error']}"
    parts = []
    if entry["change"] == "new":
        parts.append("New")
    elif entry["change"] == "take_over":
        parts.append(f"Takes over version {entry['version']}")
    fields = [f for f in entry["fields"] if f != "config"]
    if entry["config"]:
        keys = ", ".join(config_words(c) for c in entry["config"])
        fields.append(f"config ({keys})")
    if fields:
        parts.append(("changes " if parts else "Changes ") + ", ".join(fields))
    if entry.get("grant"):
        parts.append("grants run to " + ", ".join(entry["grant"]))
    if entry.get("revoke"):
        parts.append("revokes run from " + ", ".join(entry["revoke"]))
    if entry.get("runs_on_deploy"):
        parts.append("runs once deployed")
    run = entry.get("run")
    if run:
        parts.append(f"pull request run: {run['status']}")
    return "; ".join(parts) if parts else "No changes"


def config_words(change: dict[str, Any]) -> str:
    def shown(value: str | None) -> str:
        if value is None:
            return "unset"
        return value if len(value) <= 60 else value[:57] + "…"

    return f"{change['key']}: {shown(change['old'])} → {shown(change['new'])}"


def runs_code(changed: dict[str, Any]) -> bool:
    """Whether a change is one a run should try: new code, requirements or config. A chart or setting isn't."""
    return any(k in changed for k in ("source_code", "requirements_txt", "config"))


def pr_name(number: int, name: str) -> str:
    return PR_PREFIX.format(number=number) + name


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
    """A MotherDuck run status as Duckbuild shows it. A failure with no exit code is an interruption."""
    plain = re.sub(r"^RUN_STATUS_", "", status or "").lower()
    if plain == "failed" and exit_code is None:
        return "interrupted"
    return plain if plain in ("pending", "running", "succeeded", "failed", "cancelled") else "pending"


def snapshot_name(run_id: int) -> str:
    return f"{SNAPSHOT_PREFIX}{run_id}"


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
