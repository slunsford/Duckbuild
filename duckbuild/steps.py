"""Job steps, checked before they're saved: dbt commands people type, and work on the environment's flights, guides
and dives.

A dbt step is the part after `dbt`, e.g. `build --select tag:daily --full-refresh`. The worker adds the project,
profile and target itself, plus --state and --defer when the job defers, so steps may not set those.

A job keeps each step as a record, `{"kind": "dbt", "command": "build"}` or `{"kind": "deploy_flights"}`. Forms, the
API and exports write one as a line: the dbt command, or one of the lines in LINES, none of which is a dbt command.
"""

import shlex
from typing import Any

DBT, DEPLOY_FLIGHTS, PUBLISH_GUIDES, PUBLISH_DIVES = (
    "dbt",
    "deploy_flights",
    "publish_guides",
    "publish_dives",
)
# The steps that aren't dbt commands, as they're written and as they're shown.
LINES = {DEPLOY_FLIGHTS: "deploy flights", PUBLISH_GUIDES: "publish guides", PUBLISH_DIVES: "publish dives"}
LABELS = {DEPLOY_FLIGHTS: "Deploy Flights", PUBLISH_GUIDES: "Publish Guides", PUBLISH_DIVES: "Publish Dives"}
KIND_OF_LINE = {line: kind for kind, line in LINES.items()}
# A run's step `s`, as a line.
LINE_SQL = "coalesce(nullif(array_to_string(s.args, ' '), ''), replace(s.kind, '_', ' '))"
# The step a run `r` is named by: its first, unless that's only installing packages.
FIRST_SQL = (
    f"(select {LINE_SQL} from run_steps s where s.run_id = r.id"
    " order by coalesce(s.args[1] = 'deps', false), s.position limit 1)"
)
# Whether a run `r` has a dbt step, so it built or checked models rather than only shipping flights, guides or dives.
HAS_DBT_SQL = "exists (select 1 from run_steps ds where ds.run_id = r.id and ds.kind = 'dbt')"

# Whether a run `r` built: it has dbt steps and all of them succeeded, whatever came of its other steps.
BUILT_SQL = (
    f"({HAS_DBT_SQL} and not exists (select 1 from run_steps ds where ds.run_id = r.id and ds.kind = 'dbt'"
    " and ds.status <> 'success'))"
)

# Subcommands a job may run. Anything that installs, signs in or changes dbt itself is left out.
ALLOWED = {
    "build",
    "clone",
    "compile",
    "deps",
    "docs",
    "list",
    "ls",
    "parse",
    "run",
    "run-operation",
    "seed",
    "show",
    "snapshot",
    "source",
    "test",
}
# A project with one of these gets `dbt deps` as its first step automatically.
PACKAGE_FILES = ("packages.yml", "dependencies.yml")
# Steps that touch no database, so a run made only of these needs no token.
OFFLINE = {"parse", "deps"}
# Successful runs with one of these leave a manifest worth deferring to.
STATE = {"build", "run", "seed", "snapshot"}
# Steps that take --state and --defer.
DEFERRABLE = {"build", "clone", "compile", "list", "ls", "run", "seed", "show", "snapshot", "test"}
# Flags the worker sets.
RESERVED = {
    "--project-dir": "Duckbuild sets the project directory.",
    "--profiles-dir": "Duckbuild writes the profile for each run.",
    "--profile": "Duckbuild writes the profile for each run.",
    "--target": "The environment sets the target.",
    "-t": "The environment sets the target.",
    "--target-path": "Duckbuild keeps each run's artifacts.",
    "--log-path": "Duckbuild keeps each run's log.",
    "--state": "Use the Defer To setting.",
    "--defer-state": "Use the Defer To setting.",
    "--defer": "Use the Defer To setting.",
    "--no-defer": "Use the Defer To setting.",
}
MAX_STEPS = 20
MAX_LENGTH = 2000


class StepError(ValueError):
    pass


def parse(line: str) -> list[str]:
    """A typed step as arguments after `dbt`. Raises StepError with a reason a person can act on."""
    if len(line) > MAX_LENGTH:
        raise StepError(f"Keep a step under {MAX_LENGTH} characters.")
    try:
        args = shlex.split(line)
    except ValueError as e:
        raise StepError(f"Couldn't read this step: {e}.") from None
    if args and args[0] == "dbt":
        args = args[1:]
    if not args:
        raise StepError("Enter a dbt command, e.g. build --select tag:daily.")
    if args[0] not in ALLOWED:
        raise StepError(f"dbt {args[0]} can't run in a job. Use one of: {', '.join(sorted(ALLOWED))}.")
    for arg in args[1:]:
        flag = arg.split("=", 1)[0]
        if flag in RESERVED:
            raise StepError(f"Remove {flag}: {RESERVED[flag]}")
        if arg.startswith("-t") and not arg.startswith("--"):
            raise StepError(f"Remove {arg}: {RESERVED['-t']}")
    return args


def normalize(line: str) -> str:
    """A valid step's line: without the leading `dbt`, quoted only where needed."""
    if kind := kind_of(line):
        return LINES[kind]
    return shlex.join(parse(line))


def kind_of(line: str) -> str | None:
    """Which of the steps that aren't dbt commands a line is, or None."""
    return KIND_OF_LINE.get(" ".join(line.lower().split()))


def record(line: str) -> dict[str, Any]:
    """A valid step's line as a job keeps it."""
    kind = kind_of(line)
    return {"kind": kind} if kind else {"kind": DBT, "command": line}


def line(step: dict[str, Any]) -> str:
    """A kept step as a line."""
    return step["command"] if step["kind"] == DBT else LINES[step["kind"]]


def lines(kept: list[dict[str, Any]]) -> list[str]:
    return [line(s) for s in kept]


def shown(text: str) -> str:
    """A step's line as people see it: Deploy Flights, or dbt build."""
    kind = kind_of(text)
    return LABELS[kind] if kind else f"dbt {text}"


def problem(kept: list[str], env: dict[str, Any]) -> str | None:
    """Why an environment can't run these steps, or None."""
    kinds = {kind_of(text) or DBT for text in kept}
    if DBT in kinds and not env["target_database"]:
        return f"{env['name']} has no target database, so it can't run dbt."
    if DEPLOY_FLIGHTS in kinds and not env["raw_database"]:
        return f"{env['name']} has no raw database, so it can't deploy flights."
    return None


def parse_all(lines: list[str]) -> tuple[list[str], dict[int, str]]:
    """Normalized steps from form input, skipping blank lines, and errors by position."""
    steps: list[str] = []
    errors: dict[int, str] = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            steps.append(normalize(line))
        except StepError as e:
            steps.append(line.strip())
            errors[len(steps) - 1] = str(e)
    if len(steps) > MAX_STEPS:
        errors[MAX_STEPS] = f"A job can have up to {MAX_STEPS} steps."
    return steps, errors
