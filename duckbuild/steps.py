"""Job steps, checked before they're saved: dbt commands people type, and work on the environment's flights, guides
and dives.

A dbt step is the part after `dbt`, e.g. `build --select tag:daily --full-refresh`. The worker adds the project,
profile and target itself, plus --state and --defer when the run defers, so steps may not set those.

A job keeps each step as a record, `{"kind": "dbt", "command": "build"}` or `{"kind": "deploy_flights"}`. Forms, the
API and exports write one as a line: the dbt command, or one of the lines in LINES, none of which is a dbt command.
A Run Flights step's line can go on to say which flights it runs and how:

    run flights                          every flight
    run flights --changed                the flights whose deployed version hasn't run successfully yet
    run flights --only orders customers  these ones
                --at-once 3              at most three side by side
                --if-one-fails stop      or build: go on without it
                --every-run              whatever each flight's cadence

A custom run can also be asked for flights by name, `flight orders+ customers`: a `+` after one, as in a dbt selector,
builds what's downstream of what it loaded once they've all run.
"""

import shlex
from typing import Any

DBT, CHECK_FLIGHTS, DEPLOY_FLIGHTS, RUN_FLIGHTS, PUBLISH_GUIDES, PUBLISH_DIVES = (
    "dbt",
    "check_flights",
    "deploy_flights",
    "run_flights",
    "publish_guides",
    "publish_dives",
)
# The steps that aren't dbt commands, as they're written and as they're shown. Check Flights is a CI job's: it says
# what deploying a pull request's flights would change, and deploys nothing.
LINES = {
    CHECK_FLIGHTS: "check flights",
    DEPLOY_FLIGHTS: "deploy flights",
    RUN_FLIGHTS: "run flights",
    PUBLISH_GUIDES: "publish guides",
    PUBLISH_DIVES: "publish dives",
}
LABELS = {
    CHECK_FLIGHTS: "Check Flights",
    DEPLOY_FLIGHTS: "Deploy Flights",
    RUN_FLIGHTS: "Run Flights",
    PUBLISH_GUIDES: "Publish Guides",
    PUBLISH_DIVES: "Publish Dives",
}
KIND_OF_LINE = {line: kind for kind, line in LINES.items()}
# A run's step `s`, as a line.
LINE_SQL = (
    "case when s.kind = 'dbt' then array_to_string(s.args, ' ')"
    " else concat_ws(' ', replace(s.kind, '_', ' '), nullif(array_to_string(s.args, ' '), '')) end"
)
# Which flights a Run Flights step runs, and what a run does when one of them fails.
ALL, CHANGED, CHOSEN = "all", "changed", "chosen"
BUILD, STOP = "build", "stop"
MOST_AT_ONCE = 50
# What a run `r` is named by: the flights typed, or its first step, unless that's only installing packages.
FIRST_SQL = (
    f"coalesce(r.flight_command, (select {LINE_SQL} from run_steps s where s.run_id = r.id"
    " order by coalesce(s.args[1] = 'deps', false), s.position limit 1))"
)
# Whether a run `r` has a dbt step of its own, not one an earlier run finished for it, so it built or checked models
# rather than only shipping flights, guides or dives.
HAS_DBT_SQL = "exists (select 1 from run_steps ds where ds.run_id = r.id and ds.kind = 'dbt' and ds.from_run_id is null)"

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
    "--project-dir": "Each run sets its own project directory.",
    "--profiles-dir": "Each run writes its own profile.",
    "--profile": "Each run writes its own profile.",
    "--target": "The environment sets the target.",
    "-t": "The environment sets the target.",
    "--target-path": "Each run's artifacts are kept for it.",
    "--log-path": "Each run's log is kept for it.",
    "--state": "It's set for a command that needs it.",
    "--defer-state": "It's set for a command that needs it.",
    "--defer": "It's set for a command that needs it.",
    "--no-defer": "It's set for a command that needs it.",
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


def compares(args: list[str]) -> bool:
    """Whether a dbt command picks nodes by comparing with an earlier build, so it needs that build's artifacts. A
    selector from selectors.yml may."""
    return any(method in arg for arg in args for method in ("state:", "result:", "source_status:")) or any(
        arg.split("=", 1)[0] == "--selector" for arg in args
    )


# What dbt retry runs again as it was: it takes its nodes from the results, and the rest from what they record of the
# command, which isn't every flag.
RETRIED = {"build", "run", "seed", "snapshot", "test"}
RETRIED_FLAGS = {"--select", "-s", "--models", "-m", "--exclude", "--selector", "--full-refresh"}


def retries(args: list[str]) -> bool:
    """Whether dbt retry can finish a dbt command that failed."""
    return args[0] in RETRIED and all(
        a.split("=", 1)[0] in RETRIED_FLAGS for a in args[1:] if a.startswith("-")
    )


def queries(args: list[str]) -> bool:
    """Whether a dbt command is a query typed in, which dbt puts in its manifest as if the project had it."""
    return any(arg.split("=", 1)[0] == "--inline" for arg in args)


def normalize(line: str) -> str:
    """A valid step's line: without the leading `dbt`, quoted only where needed."""
    kind = kind_of(line)
    if kind == RUN_FLIGHTS:
        return run_flights_line(parse_run_flights(line))
    if kind:
        return LINES[kind]
    return shlex.join(parse(line))


def kind_of(line: str) -> str | None:
    """Which of the steps that aren't dbt commands a line is, or None."""
    words = line.lower().split()
    return RUN_FLIGHTS if words[:2] == ["run", "flights"] else KIND_OF_LINE.get(" ".join(words))


def parse_run_flights(line: str) -> dict[str, Any]:
    """A typed Run Flights step as a job keeps it. Raises StepError with a reason a person can act on."""
    if len(line) > MAX_LENGTH:
        raise StepError(f"Keep a step under {MAX_LENGTH} characters.")
    try:
        words = shlex.split(line)[2:]
    except ValueError as e:
        raise StepError(f"Couldn't read this step: {e}.") from None
    step: dict[str, Any] = {"kind": RUN_FLIGHTS, "which": ALL}
    while words:
        flag = words.pop(0)
        if flag in ("--changed", "--only") and step["which"] != ALL:
            raise StepError("Use --changed or --only once, not both.")
        if flag == "--changed":
            step["which"] = CHANGED
        elif flag == "--only":
            names: list[str] = []
            while words and not words[0].startswith("--"):
                if (name := words.pop(0)) not in names:
                    names.append(name)
            if not names:
                raise StepError("Choose at least one flight to run.")
            step |= {"which": CHOSEN, "flights": names}
        elif flag == "--at-once":
            value = words.pop(0) if words else ""
            if not (value.isdecimal() and 1 <= int(value) <= MOST_AT_ONCE):
                raise StepError(f"Run 1 to {MOST_AT_ONCE} flights at once.")
            step["at_once"] = int(value)
        elif flag == "--every-run":
            step["every_run"] = True
        elif flag == "--if-one-fails":
            value = words.pop(0) if words else ""
            if value not in (BUILD, STOP):
                raise StepError("--if-one-fails is build or stop.")
            step["if_one_fails"] = value
        else:
            raise StepError(
                f"Run Flights doesn't take {flag}. Use --changed, --only, --at-once, --if-one-fails or --every-run."
            )
    if step.get("if_one_fails") == _if_one_fails(step["which"]):
        del step["if_one_fails"]
    # A changed flight runs whatever its cadence says.
    if step["which"] == CHANGED:
        step.pop("every_run", None)
    return step


def _if_one_fails(which: str) -> str:
    """What a run does when a flight fails, unless its step says: models that changed with a flight may expect what it
    was to load, and otherwise one broken source doesn't hold up the rest."""
    return STOP if which == CHANGED else BUILD


def run_flights_view(text: str) -> dict[str, Any]:
    """A Run Flights line as the job form's row shows it, even one with something to fix."""
    try:
        step = parse_run_flights(text)
    except StepError:
        step = {"which": CHOSEN if "--only" in text else CHANGED if "--changed" in text else ALL}
    return {
        "which": step["which"],
        "flights": step.get("flights", []),
        "at_once": step.get("at_once"),
        "if_one_fails": BUILD if goes_on(step) else STOP,
        "every_run": step.get("every_run", False),
    }


def pull_request_problem(kept: list[str]) -> str | None:
    """Why a CI job can't have these steps, or None. It runs dbt and the flights a pull request changes, and publishes
    its guides and dives as previews."""
    kinds = {kind_of(text) for text in kept}
    if DEPLOY_FLIGHTS in kinds:
        return "A CI job can't deploy flights: it runs the ones a pull request changes as flights of its own."
    if any(kind_of(text) == RUN_FLIGHTS and parse_run_flights(text)["which"] != CHANGED for text in kept):
        return "A CI job runs only the flights a pull request changes: run flights --changed."
    return None


def goes_on(step: dict[str, Any]) -> bool:
    """Whether a run goes on when one of its Run Flights step's flights fails."""
    return step.get("if_one_fails", _if_one_fails(step["which"])) == BUILD


def run_flights_line(step: dict[str, Any]) -> str:
    words = [LINES[RUN_FLIGHTS]]
    if step["which"] == CHANGED:
        words.append("--changed")
    elif step["which"] == CHOSEN:
        words += ["--only", *(shlex.quote(name) for name in step["flights"])]
    if step.get("at_once"):
        words += ["--at-once", str(step["at_once"])]
    if step.get("if_one_fails"):
        words += ["--if-one-fails", step["if_one_fails"]]
    if step.get("every_run"):
        words.append("--every-run")
    return " ".join(words)


FLIGHT = "flight"


def is_flight_command(text: str) -> bool:
    return text.split()[:1] == [FLIGHT]


def parse_flight_command(text: str) -> tuple[list[str], list[str]]:
    """The flights `flight orders+ customers` runs, and those of them to build downstream of. Raises StepError."""
    if len(text) > MAX_LENGTH:
        raise StepError(f"Keep a command under {MAX_LENGTH} characters.")
    try:
        words = shlex.split(text)[1:]
    except ValueError as e:
        raise StepError(f"Couldn't read this command: {e}.") from None
    if not words:
        raise StepError(
            "Name a flight to run, e.g. flight orders, or flight orders+ to build downstream of it too."
        )
    names: list[str] = []
    downstream: list[str] = []
    for word in words:
        if word.startswith("-"):
            raise StepError(f"flight takes only the names of flights, so remove {word}.")
        name = word.removesuffix("+")
        if not name or name.startswith("+"):
            raise StepError(f"{word} isn't a flight. A + goes after a name: {name.strip('+') or 'orders'}+.")
        if name not in names:
            names.append(name)
        if word.endswith("+") and name not in downstream:
            downstream.append(name)
    return names, downstream


def flight_command(names: list[str], downstream: list[str]) -> str:
    return " ".join([FLIGHT, *(shlex.quote(n) + ("+" if n in downstream else "") for n in names)])


def flight_steps(text: str) -> list[dict[str, Any]]:
    """The steps of a custom run of flights. The build is narrowed once the flights have loaded something."""
    names, downstream = parse_flight_command(text)
    # Asked for by name, they run whatever their cadence says.
    run = {"kind": RUN_FLIGHTS, "which": CHOSEN, "flights": names, "every_run": True}
    return [run, {"kind": DBT, "command": "build"}] if downstream else [run]


def typed(text: str) -> str:
    """A valid command as it's typed in full: dbt build, or flight orders+."""
    if is_flight_command(text):
        return flight_command(*parse_flight_command(text))
    return f"dbt {normalize(text)}"


def record(line: str) -> dict[str, Any]:
    """A valid step's line as a job keeps it."""
    kind = kind_of(line)
    if kind == RUN_FLIGHTS:
        return parse_run_flights(line)
    return {"kind": kind} if kind else {"kind": DBT, "command": line}


def line(step: dict[str, Any]) -> str:
    """A kept step as a line."""
    if step["kind"] == RUN_FLIGHTS:
        return run_flights_line(step)
    return step["command"] if step["kind"] == DBT else LINES[step["kind"]]


def run_args(step: dict[str, Any]) -> list[str]:
    """What a run keeps beside a step's kind: a dbt command's arguments, or the rest of a Run Flights step's line."""
    if step["kind"] == DBT:
        return parse(step["command"])
    return run_flights_line(step).split(" ")[2:] if step["kind"] == RUN_FLIGHTS else []


def run_line(kind: str, args: list[str]) -> str:
    """A run's step as a line."""
    return shlex.join(args) if kind == DBT else " ".join([LINES[kind], *args])


def lines(kept: list[dict[str, Any]]) -> list[str]:
    return [line(s) for s in kept]


def shown(text: str) -> str:
    """A step's line as people see it: Deploy Flights, Run Flights: orders, or dbt build."""
    if is_flight_command(text):
        return text
    kind = kind_of(text)
    if kind == RUN_FLIGHTS:
        step = parse_run_flights(text)
        what = "Changed" if step["which"] == CHANGED else ", ".join(step.get("flights", []))
        return LABELS[kind] + (f": {what}" if what else "")
    return LABELS[kind] if kind else f"dbt {text}"


def runs_flight(kept: list[dict[str, Any]], name: str) -> bool:
    """Whether a job with these steps runs a flight whenever the job runs: changed flights run only once."""
    return any(s["kind"] == RUN_FLIGHTS and (s["which"] == ALL or name in s.get("flights", [])) for s in kept)


def runs_flight_every_run(kept: list[dict[str, Any]], name: str) -> bool:
    """Whether a job with these steps runs a flight every time, whatever its cadence (--every-run)."""
    return any(
        s["kind"] == RUN_FLIGHTS
        and s.get("every_run")
        and (s["which"] == ALL or name in s.get("flights", []))
        for s in kept
    )


def problem(kept: list[str], env: dict[str, Any]) -> str | None:
    """Why an environment can't run these steps, or None."""
    kinds = {kind_of(text) or DBT for text in kept}
    if DBT in kinds and not env["target_database"]:
        return f"{env['name']} has no target database, so it can't run dbt."
    if DEPLOY_FLIGHTS in kinds and not env["raw_database"]:
        return f"{env['name']} has no raw database, so it can't deploy flights."
    if RUN_FLIGHTS in kinds and not env["raw_database"]:
        return f"{env['name']} has no raw database, so it has no flights to run."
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
