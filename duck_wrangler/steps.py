"""Job steps: dbt commands people type, checked before they're saved.

A step is the part after `dbt`, e.g. `build --select tag:daily --full-refresh`.
The worker adds the project, profile and target itself, plus --state and
--defer when the job defers, so steps may not set those.
"""

import shlex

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
    "--project-dir": "Duck Wrangler sets the project directory.",
    "--profiles-dir": "Duck Wrangler writes the profile for each run.",
    "--profile": "Duck Wrangler writes the profile for each run.",
    "--target": "The environment sets the target.",
    "-t": "The environment sets the target.",
    "--target-path": "Duck Wrangler keeps each run's artifacts.",
    "--log-path": "Duck Wrangler keeps each run's log.",
    "--state": "Use the job's Defer to setting.",
    "--defer-state": "Use the job's Defer to setting.",
    "--defer": "Use the job's Defer to setting.",
    "--no-defer": "Use the job's Defer to setting.",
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
    """How a valid step is stored and shown: without the leading `dbt`, quoted only where needed."""
    return shlex.join(parse(line))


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
