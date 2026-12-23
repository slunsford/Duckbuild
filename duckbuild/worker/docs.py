"""Building an environment's docs site after a run or a docs refresh, and removing a pull request's preview.

A run that wrote a manifest, or a docs refresh task, rebuilds its environment's site (a pull request's run, its
preview) from that manifest, the latest result of each node, and the pages directory in the run's own checkout. The site is written
to a new build directory and docs_sites is pointed at it in one update, so a reader never sees half a site. The
build before it is kept for a reader whose page still refers to its files; older ones are removed.
"""

import json
import logging
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from duckbuild import tasks
from duckbuild.db import Conn
from duckbuild.docs import site as docs_site
from duckbuild.docs.build import Inputs, build_site
from duckbuild.steps import HAS_DBT_SQL
from duckbuild.worker import artifacts

log = logging.getLogger(__name__)

# How many hand-written links that resolve to nothing the run's log names before it just counts the rest.
SHOWN_BROKEN = 10


def site_dir(artifacts_dir: Path, environment_id: int) -> Path:
    return artifacts_dir / "docs" / str(environment_id)


def latest_results(
    conn: Conn, environment_id: int, run_id: int | None, pr_number: int | None
) -> dict[str, dict[str, Any]]:
    """Each node's latest result in the environment. A preview prefers its own run's, then the environment's.

    A node skipped because something upstream failed keeps its last real result: being skipped says nothing about
    the node, and the run that failed upstream shows the failure."""
    rows = conn.execute(
        "select distinct on (n.unique_id) n.unique_id, n.status, (n.detail->>'rows')::bigint as rows, n.execution_time,"
        " coalesce(r.finished_at, now()) as finished_at, r.number as run_number"
        " from run_nodes n join runs r on r.id = n.run_id"
        " where r.environment_id = %s and r.kind = 'job' and (r.pr_number is null or r.id = %s)"
        " and n.status <> 'skipped'"
        " order by n.unique_id, (r.id = %s) and %s desc, r.finished_at desc nulls first, r.id desc, n.step desc",
        (environment_id, run_id, run_id, pr_number is not None),
    ).fetchall()
    return {r["unique_id"]: dict(r) for r in rows}


def latest_catalog(
    conn: Conn, artifacts_dir: Path, environment_id: int, run_id: int | None
) -> dict[str, Any] | None:
    """The newest catalog.json among this run (if a run is building the site) and the environment's recent runs:
    column types from the database.

    Only `dbt docs generate` writes one, so most runs don't, and the last one written is used until another is."""
    candidates = ([run_id] if run_id is not None else []) + [
        r["id"]
        for r in conn.execute(
            f"select id from runs r where environment_id = %s and kind = 'job' and {HAS_DBT_SQL}"
            " and pr_number is null and id is distinct from %s order by id desc limit 50",
            (environment_id, run_id),
        ).fetchall()
    ]
    for candidate in candidates:
        path = artifacts.run_artifacts_dir(artifacts_dir, candidate) / "catalog.json"
        if path.is_file():
            try:
                return json.loads(path.read_text())
            except ValueError:
                return None
    return None


def publish(
    conn: Conn,
    artifacts_dir: Path,
    *,
    run_id: int | None = None,
    task_id: int | None = None,
    pr_number: int | None = None,
    env: dict[str, Any],
    project: dict[str, Any],
    checkout: Path,
    manifest_path: Path,
    git_sha: str | None,
    git_ref: str | None,
    write_log,
) -> None:
    """Build and switch to a new build of the site, from a run's manifest or a docs refresh task's. Never raises: the
    docs never fail a run."""
    try:
        manifest = json.loads(manifest_path.read_text())
    except OSError, ValueError:
        write_log("The docs weren't updated: the manifest couldn't be read.")
        return
    pages_dir = (checkout / (project.get("pages_dir") or "pages")).resolve()
    if not pages_dir.is_relative_to(checkout.resolve()):
        pages_dir = None
    root = site_dir(artifacts_dir, env["id"])
    source = f"{run_id}" if run_id is not None else f"t{task_id}"
    build = f"{'pr' + str(pr_number) + '-' if pr_number else ''}{source}-{secrets.token_hex(3)}"
    try:
        rendered = build_site(
            Inputs(
                manifest=manifest,
                results=latest_results(conn, env["id"], run_id, pr_number),
                catalog=latest_catalog(conn, artifacts_dir, env["id"], run_id),
                pages_dir=pages_dir,
                git_sha=git_sha,
                git_ref=git_ref,
                rendered_at=datetime.now(UTC),
            ),
            root / build,
        )
    except Exception:
        log.exception(
            "Building the docs from %s failed", f"run {run_id}" if run_id is not None else f"task {task_id}"
        )
        shutil.rmtree(root / build, ignore_errors=True)
        write_log("The docs weren't updated: an internal error; see the worker log.")
        return
    previous = conn.execute(
        "select build from docs_sites where environment_id = %s and pr_number is not distinct from %s",
        (env["id"], pr_number),
    ).fetchone()
    conn.execute(
        "insert into docs_sites (environment_id, pr_number, build, run_id, task_id, git_sha, broken_links)"
        " values (%s, %s, %s, %s, %s, %s, %s)"
        " on conflict (environment_id, coalesce(pr_number, 0)) do update"
        " set build = excluded.build, run_id = excluded.run_id, task_id = excluded.task_id,"
        " git_sha = excluded.git_sha, broken_links = excluded.broken_links, rendered_at = now()",
        (env["id"], pr_number, build, run_id, task_id, git_sha, Jsonb(rendered.broken_links)),
    )
    _prune(root, pr_number, keep={build, previous["build"] if previous else ""})
    write_log(f"Updated the docs: {rendered.pages} page{'s' if rendered.pages != 1 else ''}")
    for broken in rendered.broken_links[:SHOWN_BROKEN]:
        write_log(f"  A link in {broken['page']} goes nowhere: {broken['link']}")
    if len(rendered.broken_links) > SHOWN_BROKEN:
        write_log(f"  …and {len(rendered.broken_links) - SHOWN_BROKEN} more links that go nowhere")


def _prune(root: Path, pr_number: int | None, keep: set[str]) -> None:
    """Remove this site's older builds: the environment's, or the one pull request's."""
    prefix = f"pr{pr_number}-" if pr_number else None
    for entry in root.iterdir() if root.is_dir() else []:
        if entry.name in keep or not entry.is_dir():
            continue
        mine = entry.name.startswith(prefix) if prefix else not entry.name.startswith("pr")
        if mine:
            shutil.rmtree(entry, ignore_errors=True)


def remove_preview(conn: Conn, artifacts_dir: Path, environment_id: int, pr_number: int) -> bool:
    """Delete a closed pull request's preview of an environment's docs. Returns whether there was one."""
    row = conn.execute(
        "delete from docs_sites where environment_id = %s and pr_number = %s returning build",
        (environment_id, pr_number),
    ).fetchone()
    root = site_dir(artifacts_dir, environment_id)
    for entry in root.iterdir() if root.is_dir() else []:
        if entry.name.startswith(f"pr{pr_number}-"):
            shutil.rmtree(entry, ignore_errors=True)
    return row is not None


def refresh_unreadable(conn: Conn, artifacts_dir: Path) -> int:
    """Queue a docs refresh in each active environment whose docs this version can't read, as when an update changes
    their format. Previews are left to their pull request's next run. Returns how many were queued."""
    sites = conn.execute(
        "select d.environment_id, d.build from docs_sites d join environments e on e.id = d.environment_id"
        " where d.pr_number is null and e.active and e.target_database is not null order by e.production desc, e.id"
    ).fetchall()
    queued = 0
    for site in sites:
        id = site["environment_id"]
        if docs_site.load(site_dir(artifacts_dir, id) / site["build"]) is not None:
            continue
        if not tasks.docs_waiting(conn, id) and not tasks.docs_refreshing(conn, id):
            tasks.enqueue(conn, environment_id=id, kind="docs", trigger="update")
            queued += 1
    return queued
