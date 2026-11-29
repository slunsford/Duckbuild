"""Starting points for the New job form: a type fills in the steps, trigger and defer target.

CI and merge jobs build only what changed, so both start from `state:modified+` and defer to
their own environment. Its latest successful run, which a pull request never is, supplies the
state to compare against, and unbuilt models resolve to its normal target database.
"""

from typing import Any

CHANGED_ONLY = "build --select state:modified+"

CUSTOM, CI, MERGE, FLIGHTS = "custom", "ci", "merge", "flights"
KINDS = (CUSTOM, CI, MERGE, FLIGHTS)


def _follows(env: dict[str, Any]) -> str:
    match env["ref_kind"]:
        case "branch":
            return f"a merge to {env['ref_name']}"
        case "tag":
            return f"{env['ref_name']} being pushed"
        case "release":
            return "a release being published"
        case _:
            return "a release or prerelease being published"


def choices(env: dict[str, Any]) -> list[dict[str, str]]:
    """What the form offers, in order, each with a line saying what it sets up."""
    return [
        {
            "kind": CUSTOM,
            "title": "Custom",
            "text": "Choose the steps and triggers yourself, e.g. a scheduled build.",
        },
        {"kind": CI, "title": "CI", "text": "Builds what changed in each pull request and reports on it."},
        {"kind": MERGE, "title": "Merge/Release", "text": f"Builds what changed after {_follows(env)}."},
        {
            "kind": FLIGHTS,
            "title": "Flights landed",
            "text": "Builds what reads the data flights just loaded.",
        },
    ]


def merge_name(env: dict[str, Any]) -> str:
    """A merge job's default name: a merge build when the environment follows a branch, a release build otherwise."""
    return f"{merge_word(env)} build"


def starting_values(kind: str, env: dict[str, Any]) -> dict[str, Any]:
    """The New job form's values for a type. An unknown type is a custom job."""
    base: dict[str, Any] = {
        "steps": ["build"],
        "enabled": True,
        "pr_isolation": "database",
        "diff_samples": 20,
        "landed_wait_minutes": 2,
        "landed_deadline_hours": 3,
    }
    if kind == CI:
        return {
            **base,
            "name": "Pull request CI",
            "steps": [CHANGED_ONLY],
            "on_pull_request": True,
            "defer_environment_id": env["id"],
        }
    if kind == MERGE:
        return {
            **base,
            "name": merge_name(env),
            "steps": [CHANGED_ONLY],
            "on_merges_and_releases": True,
            "defer_environment_id": env["id"],
        }
    if kind == FLIGHTS:
        return {**base, "name": "Flights landed build", "on_flights_landed": "each"}
    return base


def merge_word(env: dict[str, Any] | None) -> str:
    """What a merge job is called where it runs: a merge for a branch, a release for anything else.
    Unknown, such as a list row without its environment, stays general."""
    if not env or not env.get("ref_kind"):
        return "Merge/Release"
    return "Merge" if env["ref_kind"] == "branch" else "Release"


def label(job: dict[str, Any]) -> str | None:
    """A saved job's type as shown on badges, or None for a custom job."""
    kind = kind_of(job)
    if kind == CI:
        return "CI"
    if kind == FLIGHTS:
        return "Flights"
    return merge_word(job) if kind == MERGE else None


def has_triggers(job: dict[str, Any]) -> bool:
    return bool(
        job.get("on_pull_request") or job.get("on_merges_and_releases") or job.get("on_flights_landed")
    )


def normalize(kind: str | None) -> str:
    return kind if kind in KINDS else CUSTOM


def kind_of(job: dict[str, Any]) -> str:
    """The type a saved job is edited as, from its triggers: one trigger is CI, merge or flights landed, anything
    else custom."""
    pull, ref, landed = (
        bool(job.get("on_pull_request")),
        bool(job.get("on_merges_and_releases")),
        bool(job.get("on_flights_landed")),
    )
    if pull and not ref and not landed:
        return CI
    if ref and not pull and not landed:
        return MERGE
    if landed and not pull and not ref:
        return FLIGHTS
    return CUSTOM
