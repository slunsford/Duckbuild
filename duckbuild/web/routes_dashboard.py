"""The dashboard: what's running, what's failing, what's next, and what still needs setting up."""

import hashlib
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.responses import Response

from duckbuild import checks, schedules
from duckbuild import steps as step_sql
from duckbuild.db import Conn
from duckbuild.web import health, trends
from duckbuild.web.context import Viewer

router = APIRouter()


def setup_steps(conn: Conn, project_id: int | None) -> list[dict[str, Any]]:
    """What an admin still has to do before jobs can run and alerts can go out."""
    row = conn.execute(
        "select (select count(*) from projects) as projects,"
        " i.resend_secret_id is not null and i.sender_address is not null as email,"
        " i.github_app_id is not null and i.github_key_secret_id is not null"
        "  and i.github_webhook_secret_id is not null as github,"
        " i.github_app_id, i.github_key_secret_id, i.github_check_requested_at, i.github_check_started_at,"
        " i.github_checked_at, i.github_check,"
        # Only a repository on github.com goes through the app; before there's a project, assume it will.
        " not exists (select 1 from projects) or exists (select 1 from projects"
        "  where repo_url like 'https://github.com/%%' or repo_url like 'git@github.com:%%') as on_github,"
        " (select count(*) from connections) as connections,"
        " (select count(*) from connections where token_secret_id is null) as tokenless,"
        " (select count(*) from environments where project_id = %(p)s) as environments,"
        " (select count(*) from jobs j join environments e on e.id = j.environment_id"
        "  where e.project_id = %(p)s) as jobs"
        " from instance i",
        {"p": project_id},
    ).fetchone()
    assert row is not None
    # A token MotherDuck refused, or that signs in as another account, keeps the step open until it's fixed.
    failed = conn.execute(
        "select id, name from connections where token_secret_id is not null and check_error is not null"
        " and check_requested_at is null and check_started_at is null order by lower(name)"
    ).fetchall()
    connection_step = {
        "done": row["connections"] > 0 and row["tokenless"] == 0,
        "label": "Add a Connection and Give Every One a Token",
        "href": "/admin/connections",
    }
    if row["tokenless"] == 0 and failed:
        connection_step = {
            "done": False,
            "label": f"Fix {failed[0]['name']}'s Token"
            if len(failed) == 1
            else "Fix the Tokens of "
            + ", ".join(f["name"] for f in failed[:-1])
            + f" and {failed[-1]['name']}",
            "href": f"/admin/connections/{failed[0]['id']}" if len(failed) == 1 else "/admin/connections",
        }
    steps = [
        {"done": row["projects"] > 0, "label": "Add a Project", "href": "/admin/projects/new"},
        connection_step,
        {"done": row["environments"] > 0, "label": "Create an Environment", "href": "/environments/new"},
        {"done": row["jobs"] > 0, "label": "Add a Job", "href": "/jobs"},
        {"done": row["email"], "label": "Set Up Email for Alerts", "href": "/admin/email"},
    ]
    if row["on_github"]:
        # Without it a private repository can't be read, and pull requests get no checks.
        github = {"done": row["github"], "label": "Set Up the GitHub App", "href": "/admin/github"}
        if row["github"] and checks.github_state(row) == "failed":
            github = {"done": False, "label": "Fix the GitHub App", "href": "/admin/github"}
        steps.insert(1, github)
    return steps


def step_keys(steps: list[dict[str, Any]]) -> list[str]:
    """A short key for each step left to do, for the cookie that keeps the checklist folded."""
    return [hashlib.sha256(s["label"].encode()).hexdigest()[:8] for s in steps if not s["done"]]


def stale_environments(conn: Conn, project_id: int | None, now: datetime) -> list[dict[str, Any]]:
    """Environments whose data hasn't been built for twice the time their schedules allow, which the Needs
    Attention card shows beside failing jobs: a job paused or switched off, or runs cancelled, fails nothing but builds
    nothing either. The schedules running now set the pace; with every one paused, the paused ones still do."""
    rows = conn.execute(
        "select e.id, e.name, e.slug, p.slug as project_slug, s.cron, s.timezone, s.created_at,"
        " s.enabled and j.enabled and not j.schedules_paused as active,"
        " (select max(finished_at) from runs r where r.environment_id = e.id and r.kind = 'job'"
        f"   and r.pr_number is null and r.finished_at is not null and {step_sql.BUILT_SQL}) as last_built"
        " from job_schedules s join jobs j on j.id = s.job_id join environments e on e.id = j.environment_id"
        " join projects p on p.id = e.project_id"
        ' where e.project_id = %s and e.active and j.steps @> \'[{"kind": "dbt"}]\' order by e.production desc, lower(e.name)',
        (project_id,),
    ).fetchall()
    envs: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        envs.setdefault(r["id"], []).append(r)
    stale = []
    for found in envs.values():
        pacing = [s for s in found if s["active"]] or found
        gaps = [g for s in pacing if (g := schedules.longest_gap(s["cron"], s["timezone"], now))]
        if not gaps:
            continue
        env = found[0]
        # Never built: counted from its first schedule, so a new environment has its first runs to get going.
        since = env["last_built"] or min(s["created_at"] for s in found)
        if now - since > 2 * min(gaps):
            stale.append({**env, "since": since})
    return stale


@router.get("/")
def dashboard(ctx: Viewer, range: int = 30, environment: str | None = None) -> Response:
    conn = ctx.conn
    if not ctx.can("operator"):
        # Viewers are for the data going into BI: its health and freshness, not how it's built.
        return ctx.render("health.html", environments=health.environments(conn, ctx.project_id))
    pid = {"p": ctx.project_id}
    days = range if range in trends.RANGES else 30
    active = conn.execute(
        "select r.id, r.number, r.kind, r.status::text as status, r.queued_at, r.started_at, e.name as environment_name,"
        " e.slug, p.slug as project_slug, j.name as job_name, r.job_id,"
        f" {step_sql.FIRST_SQL} as first_step"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " left join jobs j on j.id = r.job_id"
        " where r.status in ('queued', 'running') and e.project_id = %(p)s and e.active order by r.status desc, r.id",
        pid,
    ).fetchall()
    # Jobs and flights together, the longest failing first.
    failing = conn.execute(
        "select 'job' as kind, j.id, j.name, e.name as environment_name, p.slug as project_slug, null as slug,"
        " j.failing_since_run_id as since_id,"
        " (select number from runs where id = j.failing_since_run_id) as since_number,"
        " (select finished_at from runs where id = j.failing_since_run_id) as since"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " where j.alert_state = 'failing' and e.project_id = %(p)s and e.active"
        " union all"
        " select 'flight', f.id, f.name, e.name, p.slug, e.slug, x.id, x.run_number, coalesce(x.ended_at, x.created_at)"
        " from flights f join environments e on e.id = f.environment_id join projects p on p.id = e.project_id"
        " left join flight_runs x on x.id = f.failing_since_id"
        # A flight gone from the repository is only waiting to be deleted.
        " where f.alert_state = 'failing' and f.missing_since is null and e.project_id = %(p)s and e.active"
        " order by since nulls last",
        pid,
    ).fetchall()
    upcoming = conn.execute(
        "select min(s.next_run_at) as next_run_at, j.id as job_id, j.name as job_name,"
        " e.name as environment_name from job_schedules s join jobs j on j.id = s.job_id"
        " join environments e on e.id = j.environment_id"
        " where s.enabled and j.enabled and not j.schedules_paused and s.next_run_at is not null"
        " and e.project_id = %(p)s and e.active"
        " group by j.id, e.id order by min(s.next_run_at) limit 8",
        pid,
    ).fetchall()
    recent = conn.execute(
        "select r.id, r.number, r.kind, r.status::text as status, r.trigger, r.pr_number, r.finished_at, r.queued_at,"
        " e.name as environment_name, e.slug, p.slug as project_slug, e.ref_kind::text as ref_kind, e.ref_name,"
        " r.git_ref, j.name as job_name, u.display_name as triggered_by_name,"
        f" {step_sql.FIRST_SQL} as first_step"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " left join jobs j on j.id = r.job_id left join users u on u.id = r.triggered_by"
        " where r.status not in ('queued', 'running') and e.project_id = %(p)s and e.active order by r.id desc limit 5",
        pid,
    ).fetchall()
    setup = setup_steps(conn, ctx.project_id) if ctx.can("admin") else []
    left = step_keys(setup)
    return ctx.render(
        "dashboard.html",
        active=active,
        failing=failing,
        upcoming=upcoming,
        stale=stale_environments(conn, ctx.project_id, datetime.now(UTC)),
        recent_runs=recent,
        trends=trends.build(
            conn,
            days,
            environment or None,
            ctx.project_id,
            docs_prefix=f"/docs/{ctx.project['slug']}/"
            if ctx.project and len(ctx.projects) > 1
            else "/docs/",
        ),
        trend_ranges=trends.RANGES,
        trend_environment=environment or "",
        environment_options=conn.execute(
            "select slug, name, production from environments where project_id = %s and active"
            " order by production desc, name",
            (ctx.project_id,),
        ).fetchall(),
        setup=setup if left else [],
        setup_key=".".join(left),
        # Folded stays folded until a step it was folded without is left to do.
        setup_folded=bool(left)
        and set(left) <= set(ctx.request.cookies.get("duckbuild_setup", "").split(".")),
    )
