"""A flights environment's flights: deploying them, their pages, and their runs in MotherDuck."""

from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duckbuild import audit, flights, operations, schedules
from duckbuild.db import Conn
from duckbuild.schedules import ScheduleError
from duckbuild.web.context import Ctx, NotFound, Operator
from duckbuild.web.routes_alerts import recipients_for
from duckbuild.web.routes_schedules import _posted_schedule, blackouts_for, posted_blackout

# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")

FLIGHT_COLUMNS = (
    "f.*, e.name as environment_name, e.slug, e.flights_dir, p.slug as project_slug, p.name as project_name,"
    " e.project_id, p.repo_url,"
    " r.id as last_run_id, r.run_number as last_run_number, r.status as last_status,"
    " coalesce(r.started_at, r.created_at) as last_run_at"
)
FLIGHT_FROM = (
    " from flights f join environments e on e.id = f.environment_id join projects p on p.id = e.project_id"
    " left join lateral (select * from flight_runs x where x.flight_id = f.id"
    "   order by x.run_number desc nulls first, x.id desc limit 1) r on true"
)


def environment_flights(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where f.environment_id = %s order by f.missing_since nulls first,"
        " lower(f.name)",
        (env_id,),
    ).fetchall()


def _flights_environment(conn: Conn, project: str, slug: str) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.kind = 'flights'",
        (project, slug),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


def _flight(conn: Conn, project: str, slug: str, name: str) -> dict[str, Any]:
    flight = conn.execute(
        f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where p.slug = %s and e.slug = %s and f.name = %s",
        (project, slug, name),
    ).fetchone()
    if flight is None:
        raise NotFound()
    return flight


def _flight_run(conn: Conn, flight: dict[str, Any], run_id: int) -> dict[str, Any]:
    run = conn.execute(
        "select r.*, u.display_name as requested_by_name from flight_runs r"
        " left join users u on u.id = r.requested_by where r.id = %s and r.flight_id = %s",
        (run_id, flight["id"]),
    ).fetchone()
    if run is None:
        raise NotFound()
    return run


def flight_url(flight: dict[str, Any], env_path: str) -> str:
    return f"{env_path}/flights/{quote(flight['name'], safe='')}"


@scoped.post("/{slug}/deploy")
def deploy(project: str, slug: str, ctx: Operator) -> Response:
    env = _flights_environment(ctx.conn, project, slug)
    assert ctx.user is not None
    run_id, _ = operations.deploy_flights(ctx.conn, env["id"], "manual", ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@scoped.post("/{slug}/preview")
def preview(project: str, slug: str, ctx: Operator) -> Response:
    """Say what a deploy would change, without changing anything."""
    env = _flights_environment(ctx.conn, project, slug)
    assert ctx.user is not None
    run_id = operations.preview_flights(ctx.conn, env["id"], ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


def _flight_schedules(conn: Conn, flight_id: int) -> list[dict[str, Any]]:
    return [
        {
            **s,
            "description": schedules.describe(s["cron"]),
            "next_at": s["next_run_at"] if s["enabled"] else None,
        }
        for s in conn.execute("select * from flight_schedules where flight_id = %s order by id", (flight_id,))
    ]


@scoped.get("/{slug}/flights/{name}")
def show_flight(project: str, slug: str, name: str, ctx: Operator) -> Response:
    return _flight_page(ctx, project, slug, name)


def _flight_page(
    ctx: Ctx, project: str, slug: str, name: str, *, form=None, errors=None, status: int = 200
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    recent = ctx.conn.execute(
        "select * from flight_runs where flight_id = %s order by run_number desc nulls first, id desc limit 50",
        (flight["id"],),
    ).fetchall()
    return ctx.render(
        "flights/detail.html",
        flight=flight,
        runs=recent,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        active=any(r["status"] in flights.ACTIVE for r in recent),
        recipients=recipients_for(ctx.conn, flight_id=flight["id"]),
        inherited_recipients=recipients_for(ctx.conn, environment_id=flight["environment_id"]),
        project_recipients=recipients_for(ctx.conn, project_id=flight["project_id"]),
        schedules=_flight_schedules(ctx.conn, flight["id"]),
        blackouts=blackouts_for(ctx.conn, "flight_blackouts", "flight_id", flight["id"]),
        day_sets=schedules.DAY_SETS,
        form=form or {},
        errors=errors or {},
        status_code=status,
        weekdays=schedules.WEEKDAYS,
        frequencies=schedules.FREQUENCIES,
        hour_steps=schedules.HOUR_STEPS,
        minute_steps=schedules.MINUTE_STEPS,
        timezones=schedules.timezones(),
    )


@scoped.post("/{slug}/flights/{name}/schedules")
async def add_flight_schedule(project: str, slug: str, name: str, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    form_state, result = await _posted_schedule(ctx)
    if isinstance(result, ScheduleError):
        return _flight_page(
            ctx, project, slug, name, form=form_state, errors={"schedule": str(result)}, status=422
        )
    cron, timezone, _ = result
    assert ctx.user is not None
    operations.add_flight_schedule(ctx.conn, flight, cron, timezone, ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#schedules", status_code=303)


def _flight_schedule(ctx: Ctx, project: str, slug: str, name: str, schedule_id: int):
    flight = _flight(ctx.conn, project, slug, name)
    schedule = ctx.conn.execute(
        "select * from flight_schedules where id = %s and flight_id = %s", (schedule_id, flight["id"])
    ).fetchone()
    if schedule is None:
        raise NotFound()
    return flight, schedule


@scoped.post("/{slug}/flights/{name}/schedules/{schedule_id}/toggle")
def toggle_flight_schedule(project: str, slug: str, name: str, schedule_id: int, ctx: Operator) -> Response:
    flight, schedule = _flight_schedule(ctx, project, slug, name, schedule_id)
    assert ctx.user is not None
    operations.set_flight_schedule_enabled(ctx.conn, schedule, not schedule["enabled"], ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#schedules", status_code=303)


@scoped.post("/{slug}/flights/{name}/schedules/{schedule_id}/delete")
def delete_flight_schedule(project: str, slug: str, name: str, schedule_id: int, ctx: Operator) -> Response:
    flight, schedule = _flight_schedule(ctx, project, slug, name, schedule_id)
    assert ctx.user is not None
    operations.delete_flight_schedule(ctx.conn, schedule, ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#schedules", status_code=303)


@scoped.post("/{slug}/flights/{name}/run")
def run_flight(project: str, slug: str, name: str, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    assert ctx.user is not None
    run_id = operations.start_flight(ctx.conn, flight, ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)


@scoped.get("/{slug}/flights/{name}/runs/{run_id}")
def show_flight_run(project: str, slug: str, name: str, run_id: int, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    run = _flight_run(ctx.conn, flight, run_id)
    return ctx.render(
        "flights/run.html",
        flight=flight,
        run=run,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        finished=run["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
        steps=flights.progress(run["log"]),
    )


@scoped.post("/{slug}/flights/{name}/runs/{run_id}/cancel")
def cancel_flight_run(project: str, slug: str, name: str, run_id: int, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    run = _flight_run(ctx.conn, flight, run_id)
    assert ctx.user is not None
    operations.cancel_flight_run(ctx.conn, run["id"], ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)


@scoped.post("/{slug}/flights/{name}/blackouts")
def add_flight_blackout(
    project: str,
    slug: str,
    name: str,
    ctx: Operator,
    starts_at: Annotated[str, Form()],
    ends_at: Annotated[str, Form()],
    timezone: Annotated[str, Form()],
    days: Annotated[str, Form()],
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    form, window = posted_blackout(starts_at, ends_at, timezone, days)
    if isinstance(window, str):
        return _flight_page(ctx, project, slug, name, form=form, errors={"blackout": window}, status=422)
    start, end, timezone, days = window
    ctx.conn.execute(
        "insert into flight_blackouts (flight_id, timezone, days, starts_at, ends_at) values (%s, %s, %s, %s, %s)",
        (flight["id"], timezone, days, start, end),
    )
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "flight.blackout.create", "flight", flight["id"], form)
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#blackouts", status_code=303)


@scoped.post("/{slug}/flights/{name}/blackouts/{blackout_id}/delete")
def delete_flight_blackout(project: str, slug: str, name: str, blackout_id: int, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    row = ctx.conn.execute(
        "delete from flight_blackouts where id = %s and flight_id = %s returning id",
        (blackout_id, flight["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(
        ctx.conn, ctx.user["id"], "flight.blackout.delete", "flight", flight["id"], {"blackout": blackout_id}
    )
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#blackouts", status_code=303)
