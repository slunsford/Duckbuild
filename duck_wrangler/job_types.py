"""Starting points for the New job form: a type fills in the steps, trigger and defer target.

CI and merge jobs build only what changed, so both start from `state:modified+` and defer to
their own environment. Its latest successful run, which a pull request never is, supplies the
state to compare against, and unbuilt models resolve to its normal target database.
"""

from typing import Any

CHANGED_ONLY = "build --select state:modified+"

CUSTOM, CI, MERGE = "custom", "ci", "merge"
KINDS = (CUSTOM, CI, MERGE)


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
    ]


def merge_name(env: dict[str, Any]) -> str:
    """A merge job's default name: a merge build when the environment follows a branch, a release build otherwise."""
    return f"{merge_word(env)} build"


def starting_values(kind: str, env: dict[str, Any]) -> dict[str, Any]:
    """The New job form's values for a type. An unknown type is a custom job."""
    base: dict[str, Any] = {"steps": ["build"], "enabled": True, "pr_isolation": "database"}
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
    return merge_word(job) if kind == MERGE else None


def has_triggers(job: dict[str, Any]) -> bool:
    return bool(job.get("on_pull_request") or job.get("on_merges_and_releases"))


def normalize(kind: str | None) -> str:
    return kind if kind in KINDS else CUSTOM


def kind_of(job: dict[str, Any]) -> str:
    """The type a saved job is edited as, from its triggers: one trigger is CI or merge, anything else custom."""
    pull, ref = bool(job.get("on_pull_request")), bool(job.get("on_merges_and_releases"))
    if pull and not ref:
        return CI
    if ref and not pull:
        return MERGE
    return CUSTOM
