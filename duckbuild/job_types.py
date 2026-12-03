"""Starting points for the New job form: a type fills in the steps, trigger and defer target.

CI and merge jobs build only what changed, so both start from `state:modified+` and defer to
their own environment. Its latest successful run, which a pull request never is, supplies the
state to compare against, and unbuilt models resolve to its normal target database.
"""

import re
from typing import Any

CHANGED_ONLY = "build --select state:modified+"

# A job starts one way: on its schedules (or by hand), on pull requests, on merges, on releases, or when flights
# land. Any job can also be started by hand. Merge and release jobs share one trigger, a move of the environment's
# ref, so which one a job is follows from its environment: a merge for a branch, a release for a tag or release.
SCHEDULED, CI, MERGE, RELEASE, FLIGHTS = "scheduled", "ci", "merge", "release", "flights"
KINDS = (SCHEDULED, CI, MERGE, RELEASE, FLIGHTS)

CHOICES = [
    {
        "kind": SCHEDULED,
        "title": "Scheduled",
        "text": "Runs at the times you set, or only when started by hand.",
    },
    {"kind": CI, "title": "CI", "text": "Builds what changed in each pull request and reports on it."},
    {
        "kind": MERGE,
        "title": "Merge",
        "text": "Builds what changed after each merge to the environment's branch.",
    },
    {"kind": RELEASE, "title": "Release", "text": "Builds what changed when a release is published."},
    {
        "kind": FLIGHTS,
        "title": "Flights Landed",
        "text": "Builds what reads the data flights just loaded, after each landing or on a schedule.",
    },
]


def git_kind(env: dict[str, Any] | None) -> str | None:
    """Which of merge and release an environment gets: a merge for a branch, a release for anything else.
    None when it isn't known, such as a row without its environment."""
    if not env or not env.get("ref_kind"):
        return None
    return MERGE if env["ref_kind"] == "branch" else RELEASE


def fitting(kind: str, env: dict[str, Any]) -> str:
    """The type to offer: a merge asked for on an environment that gets releases is a release, and the other way."""
    return (git_kind(env) or kind) if kind in (MERGE, RELEASE) else kind


def starting_values(kind: str, env: dict[str, Any]) -> dict[str, Any]:
    """The New job form's values for a type. An unknown type is a scheduled job."""
    base: dict[str, Any] = {
        "steps": ["build"],
        "enabled": True,
        "pr_isolation": "database",
        "diff_samples": 20,
        "diff_skip_time_columns": True,
        "landed_wait_minutes": 2,
        "landed_deadline_hours": 3,
        "landed_window_minutes": 120,
    }
    if kind == CI:
        return {
            **base,
            "name": "CI Job",
            "steps": [CHANGED_ONLY],
            "on_pull_request": True,
            "defer_environment_id": env["id"],
        }
    if kind in (MERGE, RELEASE):
        return {
            **base,
            "name": "Merge Job" if fitting(kind, env) == MERGE else "Release Job",
            "steps": [CHANGED_ONLY],
            "on_merges_and_releases": True,
            "defer_environment_id": env["id"],
        }
    if kind == FLIGHTS:
        return {**base, "on_flights_landed": "all"}
    return base


def label(job: dict[str, Any]) -> str | None:
    """A saved job's type as shown on badges, or None for a scheduled job."""
    kind = kind_of(job)
    if kind == CI:
        return "CI"
    if kind == FLIGHTS:
        return "Flights"
    return {MERGE: "Merge", RELEASE: "Release"}.get(kind)


def named_for_type(job: dict[str, Any]) -> bool:
    """Whether a job's name already has its type in it, as a word: CI Job does, Pricing doesn't."""
    words = re.split(r"[\W_]+", (job.get("name") or "").lower())
    return (label(job) or "").lower() in filter(None, words)


def has_triggers(job: dict[str, Any]) -> bool:
    return bool(
        job.get("on_pull_request") or job.get("on_merges_and_releases") or job.get("on_flights_landed")
    )


def normalize(kind: str | None) -> str:
    return kind if kind in KINDS else SCHEDULED


def takes_schedules(job: dict[str, Any]) -> bool:
    """Whether a job can have schedules: a scheduled job runs on them, and a flights landed job is paced by them.
    A CI or merge job starts from git."""
    return not (job.get("on_pull_request") or job.get("on_merges_and_releases"))


def kind_of(job: dict[str, Any]) -> str:
    """A saved job's type, from its trigger (a job has at most one) and, for a merge or release, its environment's
    ref_kind. Without that it says only that it starts from git, as a merge."""
    if job.get("on_pull_request"):
        return CI
    if job.get("on_merges_and_releases"):
        return git_kind(job) or MERGE
    if job.get("on_flights_landed"):
        return FLIGHTS
    return SCHEDULED
