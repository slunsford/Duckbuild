"""The dashboard: what's running, what's failing, what's next, and what still needs setting up."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import Response

from duck_wrangler import schedules
from duck_wrangler.db import Conn
from duck_wrangler.web import health, trends
from duck_wrangler.web.context import Viewer
from duck_wrangler.web.routes_environments import REF_KINDS

router = APIRouter()


def setup_steps(conn: Conn, project_id: int | None) -> list[dict[str, Any]]:
    """What an admin still has to do before jobs can run and alerts can go out."""
    row = conn.execute(
        "select (select count(*) from projects) as projects,"
        " i.resend_secret_id is not null and i.sender_address is not null as email,"
        " (select count(*) from connections) as connections,"
        " (select count(*) from connections where token_secret_id is null) as tokenless,"
        " (select count(*) from environments where project_id = %(p)s) as environments,"
        " (select count(*) from jobs j join environments e on e.id = j.environment_id"
        "  where e.project_id = %(p)s) as jobs"
        " from instance i",
        {"p": project_id},
    ).fetchone()
    assert row is not None
    return [
        {"done": row["projects"] > 0, "label": "Add a project", "href": "/admin/projects/new"},
        {
            "done": row["connections"] > 0 and row["tokenless"] == 0,
            "label": "Add a connection and give every one a token",
            "href": "/admin/connections",
        },
        {"done": row["environments"] > 0, "label": "Create an environment", "href": "/environments/new"},
        {"done": row["jobs"] > 0, "label": "Add a job", "href": "/jobs"},
        {"done": row["email"], "label": "Set up email for alerts", "href": "/admin/email"},
    ]


@router.get("/")
def dashboard(ctx: Viewer, range: int = 30, environment: str | None = None) -> Response:
    conn = ctx.conn
    if not ctx.can("operator"):
        # Viewers are for the data going into BI: its health and freshness, not how it's built.
        return ctx.render("health.html", environments=health.environments(conn, ctx.project_id))
    pid = {"p": ctx.project_id}
    days = range if range in trends.RANGES else 30
    active = conn.execute(
        "select r.id, r.kind, r.status::text as status, r.queued_at, r.started_at, e.name as environment_name,"
        " e.slug, j.name as job_name, r.job_id,"
        " (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id and s.position = 1)"
        " as first_step"
        " from runs r join environments e on e.id = r.environment_id left join jobs j on j.id = r.job_id"
        " where r.status in ('queued', 'running') and e.project_id = %(p)s order by r.status desc, r.id",
        pid,
    ).fetchall()
    failing = conn.execute(
        "select j.id, j.name, e.name as environment_name, j.failing_since_run_id,"
        " (select finished_at from runs where id = j.failing_since_run_id) as since"
        " from jobs j join environments e on e.id = j.environment_id"
        " where j.alert_state = 'failing' and e.project_id = %(p)s order by since nulls last",
        pid,
    ).fetchall()
    upcoming = [
        {**s, "next_local": _local(s["next_run_at"], s["timezone"])}
        for s in conn.execute(
            "select s.next_run_at, s.timezone, s.cron, j.id as job_id, j.name as job_name,"
            " e.name as environment_name from job_schedules s join jobs j on j.id = s.job_id"
            " join environments e on e.id = j.environment_id"
            " where s.enabled and j.enabled and not j.schedules_paused and s.next_run_at is not null and e.project_id = %(p)s"
            " order by s.next_run_at limit 8",
            pid,
        )
    ]
    environments = conn.execute(
        "select e.slug, p.slug as project_slug, e.name, e.ref_kind::text as ref_kind, e.ref_name,"
        " last.id as last_id, last.status as last_status, last.finished_at as last_finished,"
        " ok.finished_at as last_success"
        " from environments e join projects p on p.id = e.project_id"
        " left join lateral (select id, status::text as status, finished_at from runs"
        "   where environment_id = e.id and status not in ('queued', 'running')"
        "   order by id desc limit 1) last on true"
        " left join lateral (select finished_at from runs where environment_id = e.id and status = 'success'"
        "   order by id desc limit 1) ok on true"
        # A local environment is never run, so it has no runs to show.
        " where e.project_id = %(p)s and e.kind <> 'local' order by e.name",
        pid,
    ).fetchall()
    recent = conn.execute(
        "select r.id, r.kind, r.status::text as status, r.trigger, r.pr_number, r.finished_at, r.queued_at,"
        " e.name as environment_name, e.ref_kind::text as ref_kind, e.ref_name, r.git_ref, j.name as job_name,"
        " u.display_name as triggered_by_name,"
        " (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id and s.position = 1)"
        " as first_step"
        " from runs r join environments e on e.id = r.environment_id left join jobs j on j.id = r.job_id"
        " left join users u on u.id = r.triggered_by"
        " where r.status not in ('queued', 'running') and e.project_id = %(p)s order by r.id desc limit 10",
        pid,
    ).fetchall()
    setup = setup_steps(conn, ctx.project_id) if ctx.can("admin") else []
    return ctx.render(
        "dashboard.html",
        active=active,
        failing=failing,
        upcoming=upcoming,
        environments=environments,
        recent_runs=recent,
        ref_kinds=REF_KINDS,
        trends=trends.build(conn, days, environment or None, ctx.project_id),
        trend_ranges=trends.RANGES,
        trend_environment=environment or "",
        environment_options=conn.execute(
            "select slug, name from environments where project_id = %s and kind <> 'local' order by name",
            (ctx.project_id,),
        ).fetchall(),
        setup=setup if any(not s["done"] for s in setup) else [],
    )


def _local(moment, timezone: str) -> str:
    return moment.astimezone(schedules.zone(timezone)).strftime("%a %H:%M %Z")
