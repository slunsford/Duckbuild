"""Merge and release jobs: a job runs when the ref its environment follows moves, and a flights environment
deploys.

An environment follows a branch, a tag, or the latest release or prerelease. A push to that branch (which is
what a merge is), a push of that tag, or a published release starts the environment's jobs that ask for it.
The run builds whatever the environment follows when it starts, so a run that's still waiting already covers
any newer commit, and another one isn't queued behind it.
"""

import logging
from typing import Any, LiteralString

from duck_wrangler import operations, runs
from duck_wrangler.db import Conn

log = logging.getLogger(__name__)


def push(conn: Conn, project_id: int, payload: dict[str, Any]) -> tuple[str, str]:
    ref = payload.get("ref") or ""
    if payload.get("deleted"):
        return "ignored", f"{ref} was deleted."
    if ref.startswith("refs/heads/"):
        kind, name = "branch", ref.removeprefix("refs/heads/")
    elif ref.startswith("refs/tags/"):
        kind, name = "tag", ref.removeprefix("refs/tags/")
    else:
        return "ignored", f"Nothing follows {ref}."
    why = f"{'Merge or push to' if kind == 'branch' else 'Tag'} {name} ({(payload.get('after') or '')[:7]})"
    return _start(
        conn,
        project_id,
        "e.ref_kind = %s::ref_kind and e.ref_name = %s",
        (kind, name),
        why,
        f"a merge to {name}" if kind == "branch" else f"the tag {name}",
    )


def release(conn: Conn, project_id: int, payload: dict[str, Any]) -> tuple[str, str]:
    action = payload.get("action")
    rel = payload.get("release") or {}
    if rel.get("draft"):
        return "ignored", "A draft release isn't published."
    tag = rel.get("tag_name") or "?"
    # `released` fires when a full release is published or a prerelease is promoted, and `published` fires for
    # any release. Each kind of environment listens to one of them, so a release starts its jobs once.
    if action == "released":
        kind = "release"
    elif action == "published":
        kind = "prerelease"
    else:
        return "ignored", f"Nothing to do for {action}."
    return _start(
        conn,
        project_id,
        "e.ref_kind = %s::ref_kind",
        (kind,),
        f"Release {tag} published",
        "a published release" if kind == "release" else "a published release or prerelease",
    )


def _start(
    conn: Conn, project_id: int, where: LiteralString, params: tuple, why: str, what: str
) -> tuple[str, str]:
    jobs = conn.execute(
        "select j.id, j.name, j.environment_id from jobs j join environments e on e.id = j.environment_id"
        f" where j.on_merges_and_releases and j.enabled and e.project_id = %s and {where} order by j.id",
        (project_id, *params),
    ).fetchall()
    # Flights environments deploy whenever what they follow moves.
    deploys = conn.execute(
        "select e.id from environments e where e.kind = 'flights' and e.project_id = %s"
        f" and {where} order by e.id",
        (project_id, *params),
    ).fetchall()
    queued = sum(operations.deploy_flights(conn, d["id"], "git", None)[1] for d in deploys)
    deployed = (
        f" Deploying the flights of {len(deploys)} environment{'s' if len(deploys) != 1 else ''}"
        + (f" ({len(deploys) - queued} already waiting)" if queued < len(deploys) else "")
        + "."
        if deploys
        else ""
    )
    # So do guides environments, publishing their guides.
    publishes = conn.execute(
        "select e.id from environments e where e.kind = 'guides' and e.project_id = %s"
        f" and {where} order by e.id",
        (project_id, *params),
    ).fetchall()
    queued = sum(operations.publish_guides(conn, g["id"], "git", None)[1] for g in publishes)
    deployed += (
        f" Publishing the guides of {len(publishes)} environment{'s' if len(publishes) != 1 else ''}"
        + (f" ({len(publishes) - queued} already waiting)" if queued < len(publishes) else "")
        + "."
        if publishes
        else ""
    )
    started = 0
    for job in jobs:
        # A run that's still waiting will build the newest commit, so it covers this one. A run that's
        # already going won't, so this one is queued behind it.
        waiting = conn.execute(
            "select id from runs where job_id = %s and status = 'queued' order by id limit 1", (job["id"],)
        ).fetchone()
        run_id = None if waiting else runs.enqueue_job(conn, job["id"], "git")
        started += run_id is not None
        conn.execute(
            "insert into trigger_log (job_id, kind, outcome, reason, run_id) values (%s, 'git', %s, %s, %s)",
            (
                job["id"],
                "skipped" if waiting else "queued",
                f"{why}. A run is already queued and will build the newest commit." if waiting else why,
                run_id,
            ),
        )
    # A dbt environment whose ref moved gets its docs re-rendered from the new commit, even when no job runs on
    # it: a parse needs no token and writes the manifest the docs are built from.
    reparsed = _reparse(conn, project_id, where, params, {j["environment_id"] for j in jobs})
    docs = f" Updating the docs of {reparsed} environment{'s' if reparsed != 1 else ''}." if reparsed else ""
    if not jobs:
        if deploys or publishes or reparsed:
            return "done", f"{why}:{deployed}{docs}"
        return "ignored", f"No enabled job runs on {what}."
    return (
        "done",
        f"{why}: queued {started} of {len(jobs)} job{'s' if len(jobs) != 1 else ''}.{deployed}{docs}",
    )


def _reparse(conn: Conn, project_id: int, where: LiteralString, params: tuple, building: set[int]) -> int:
    """Queue a `dbt parse` in each dbt environment that follows what moved and has no job building it now.

    A run that's already waiting there will check out the new commit and render the docs from it, so it covers
    this one."""
    envs = conn.execute(
        "select e.id from environments e where e.kind = 'dbt' and e.project_id = %s"
        f" and {where} order by e.id",
        (project_id, *params),
    ).fetchall()
    queued = 0
    for env in envs:
        if env["id"] in building:
            continue
        waiting = conn.execute(
            "select 1 from runs where environment_id = %s and status = 'queued' and kind = 'dbt'"
            " and pr_number is null limit 1",
            (env["id"],),
        ).fetchone()
        if not waiting:
            runs.enqueue(conn, environment_id=env["id"], steps=[["parse"]], trigger="git")
            queued += 1
    return queued
