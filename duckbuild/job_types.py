"""Starting points for the New job form: a type fills in the steps and trigger.

A scheduled job runs the environment's flights, if it has any, and builds. A merge or release job ships the whole
pipeline: it deploys the environment's flights and runs the ones that changed, builds, and in production publishes
guides and dives. A CI job checks what deploying a pull request's flights would change and runs the ones it changes. CI and merge jobs build only what changed, so both
start from `state:modified+`. Their environment's latest successful run, which a pull request never is, supplies the
state to compare against, and unbuilt models resolve to its target database.
"""

import re
from typing import Any

CHANGED_ONLY = "build --select state:modified+"

# A job starts one way: on its schedules, on pull requests, on merges or on releases. Any job can also be started by
# hand. Merge and release jobs share one trigger, a move of the environment's ref, so which one a job is follows
# from its environment: a merge for a branch, a release for a tag or release.
SCHEDULED, CI, MERGE, RELEASE = "scheduled", "ci", "merge", "release"
KINDS = (SCHEDULED, CI, MERGE, RELEASE)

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
]


def git_kind(env: dict[str, Any] | None) -> str | None:
    """Which of merge and release an environment gets: a merge for a branch, a release for anything else.
    None when it isn't known, such as a row without its environment."""
    if not env or not env.get("ref_kind"):
        return None
    return MERGE if env["ref_kind"] == "branch" else RELEASE


def fitting(kind: str, env: dict[str, Any]) -> str:
    """The type to offer: a merge asked for on an environment that gets releases is a release, and the other way. One
    that gets releases has no CI jobs, since no pull request merges into it."""
    if kind == CI:
        return CI if takes_pull_requests(env) else SCHEDULED
    return (git_kind(env) or kind) if kind in (MERGE, RELEASE) else kind


def takes_pull_requests(env: dict[str, Any]) -> bool:
    """Whether an environment follows a branch, which is what a pull request merges into."""
    return git_kind(env) != RELEASE


def shipping_steps(env: dict[str, Any]) -> list[str]:
    """What a merge or release job starts with: flights first, so the models that expect their changes build after
    them, then guides and dives, so they never describe a model that isn't there yet. Those go out from production
    only, since they're shared with the organization and another environment's would sit beside the real ones."""
    return [
        *(["deploy flights", "run flights --changed"] if env.get("raw_database") else []),
        *([CHANGED_ONLY] if env.get("target_database") else []),
        *(["publish guides", "publish dives"] if env.get("production") or not _builds(env) else []),
    ]


def _builds(env: dict[str, Any]) -> bool:
    return bool(env.get("raw_database") or env.get("target_database"))


def starting_values(kind: str, env: dict[str, Any]) -> dict[str, Any]:
    """The New job form's values for a type. An unknown type is a scheduled job."""
    base: dict[str, Any] = {
        "steps": [
            *(["run flights"] if env.get("raw_database") else []),
            *(["build"] if env.get("target_database") else []),
        ]
        or shipping_steps(env),
        "enabled": True,
        "pr_isolation": "database",
        "diff_samples": 20,
        "diff_skip_time_columns": True,
        "landed_only": False,
        "other_sources": True,
    }
    if kind == CI:
        return {
            **base,
            "name": "CI Job",
            # A pull request's flights need a config key that points them at its copy of the raw database.
            "steps": [
                *(["check flights"] if env.get("raw_database") else []),
                *(
                    ["run flights --changed"]
                    if env.get("raw_database") and env.get("flight_database_key")
                    else []
                ),
                CHANGED_ONLY,
            ],
            "on_pull_request": True,
        }
    if kind in (MERGE, RELEASE):
        return {
            **base,
            "name": "Merge Job" if fitting(kind, env) == MERGE else "Release Job",
            "steps": shipping_steps(env),
            "on_merges_and_releases": True,
        }
    # One that runs flights builds what they loaded.
    return {**base, "landed_only": bool(env.get("raw_database") and env.get("target_database"))}


def label(job: dict[str, Any]) -> str | None:
    """A saved job's type as shown on badges, or None for a scheduled job."""
    kind = kind_of(job)
    if kind == CI:
        return "CI"
    return {MERGE: "Merge", RELEASE: "Release"}.get(kind)


def named_for_type(job: dict[str, Any]) -> bool:
    """Whether a job's name already has its type in it, as a word: CI Job does, Pricing doesn't."""
    words = re.split(r"[\W_]+", (job.get("name") or "").lower())
    return (label(job) or "").lower() in filter(None, words)


def has_triggers(job: dict[str, Any]) -> bool:
    return bool(job.get("on_pull_request") or job.get("on_merges_and_releases"))


def normalize(kind: str | None) -> str:
    return kind if kind in KINDS else SCHEDULED


def takes_schedules(job: dict[str, Any]) -> bool:
    """Whether a job can have schedules: a CI, merge or release job starts from git."""
    return not (job.get("on_pull_request") or job.get("on_merges_and_releases"))


def kind_of(job: dict[str, Any]) -> str:
    """A saved job's type, from its trigger (a job has at most one) and, for a merge or release, its environment's
    ref_kind. Without that it says only that it starts from git, as a merge."""
    if job.get("on_pull_request"):
        return CI
    if job.get("on_merges_and_releases"):
        return git_kind(job) or MERGE
    return SCHEDULED
