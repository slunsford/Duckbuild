"""An environment's flights: deploying them, their pages, and their runs in MotherDuck."""

from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import flight_charts, flight_starts, flights, moves, operations, schedules
from duckbuild.db import Conn
from duckbuild.schedules import ScheduleError
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.routes_alerts import recipients_for
from duckbuild.web.routes_schedules import _posted_schedule

# The Deploy page's Flights tab, at /runs/flights.
router = APIRouter()
# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")

FLIGHT_COLUMNS = (
    "f.*, e.name as environment_name, e.slug, p.flights_dir, p.slug as project_slug, p.name as project_name,"
    " e.project_id, p.repo_url,"
    " r.id as last_run_id, r.run_number as last_run_number, r.status as last_status,"
    " coalesce(r.started_at, r.created_at) as last_run_at"
)
FLIGHT_FROM = (
    " from flights f join environments e on e.id = f.environment_id join projects p on p.id = e.project_id"
    " left join lateral (select * from flight_runs x where x.flight_id = f.id"
    "   order by x.run_number is null desc, coalesce(x.started_at, x.created_at) desc, x.id desc limit 1) r on true"
)


def environment_flights(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """The environment's flights, each with what runs it (see flight_starts.add_to) and whether to remind people that
    nothing does."""
    rows = conn.execute(
        f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where f.environment_id = %s order by f.missing_since nulls first,"
        " lower(f.name)",
        (env_id,),
    ).fetchall()
    for f in flight_starts.add_to(conn, env_id, rows):
        f["remind"] = f["remind_to_schedule"] and f["unscheduled"] and f["missing_since"] is None
    return rows


def left_behind(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """The flights moved out of this environment whose old copies are still in its account, each with where the
    flight is now."""
    found = moves.left_behind(conn, env) if env["kind"] == "deployed" else []
    for left in found:
        left["moved_to"] = conn.execute(
            "select f.name, e.name as environment_name, e.slug, p.slug as project_slug from flights f"
            " join environments e on e.id = f.environment_id join projects p on p.id = e.project_id where f.id = %s",
            (left["moved_flight_id"],),
        ).fetchone()
    return found


# The flight runs list's status choices, as flights/detail.html labels them.
FLIGHT_RUN_STATUSES = {
    "requested": "Starting",
    "pending": "Pending",
    "running": "Running",
    "succeeded": "Succeeded",
    "failed": "Failed",
    "interrupted": "Interrupted",
    "cancelled": "Cancelled",
    "error": "Didn't Start",
}

# What the filter on the flight runs list matches each word against: the run's number (with or without #), its
# flight, its environment, and who started it, in MotherDuck or in Duckbuild.
FLIGHT_RUN_MATCHES = (
    "(ltrim(w, '#') = r.run_number::text"
    " or r.flight_name ilike '%%' || w || '%%' or r.environment_name ilike '%%' || w || '%%'"
    " or r.started_by ilike '%%' || w || '%%' or u.display_name ilike '%%' || w || '%%')"
)


@router.get("/runs/flights")
def list_flight_runs(
    ctx: Operator, environment: str | None = None, before: int | None = None, q: str = "", status: str = ""
) -> Response:
    """Every run of the project's flights, newest first, 50 at a time: in one environment, with a status, or whose
    number, flight, environment or starter has every word typed in the filter. A run stays in the environment it ran
    in, after the flight moves and after either is deleted."""
    if not ctx.has_flights:
        # The tab is only there while the project has flights or runs of them, e.g. after switching projects.
        return RedirectResponse("/runs", status_code=303)
    # Those that have flights now, then the deleted ones that have runs.
    environments = ctx.conn.execute(
        "select slug, name, kind, production, false as gone from environments"
        " where project_id = %(p)s and raw_database is not null"
        " union all select x.environment_slug, max(x.environment_name), coalesce(max(e.kind), 'deployed'),"
        "  coalesce(bool_or(e.production), false), true"
        " from flight_runs x left join environments e on e.project_id = x.project_id and e.slug = x.environment_slug"
        " where x.project_id = %(p)s and e.raw_database is null group by x.environment_slug"
        " order by gone, production desc, name",
        {"p": ctx.project_id},
    ).fetchall()
    status = status if status in FLIGHT_RUN_STATUSES else ""
    rows = ctx.conn.execute(
        "select r.*, f.name as now_name, fe.slug as now_slug, e.slug, p.slug as project_slug"
        " from flight_runs r join projects p on p.id = r.project_id left join flights f on f.id = r.flight_id"
        " left join environments fe on fe.id = f.environment_id"
        " left join environments e on e.project_id = r.project_id and e.slug = r.environment_slug"
        " left join users u on u.id = r.requested_by"
        " where r.project_id = %(project)s and (%(env)s::text is null or r.environment_slug = %(env)s)"
        " and (%(before)s::bigint is null or r.id < %(before)s) and (%(status)s = '' or r.status = %(status)s)"
        # A run without a number or a starter has nulls there, which must count as no match.
        f" and not exists (select 1 from unnest(%(words)s::text[]) w where not coalesce({FLIGHT_RUN_MATCHES}, false))"
        " order by r.id desc limit 50",
        {
            "env": environment,
            "before": before,
            "project": ctx.project_id,
            "status": status,
            "words": q.split(),
        },
    ).fetchall()
    for r in rows:
        r["flight_url"] = (
            flight_url({"name": r["now_name"]}, ctx.env_path(r["project_slug"], r["now_slug"]))
            if r["now_name"]
            else None
        )
        r["url"] = f"{r['flight_url']}/runs/{r['id']}" if r["flight_url"] else f"/runs/flights/{r['id']}"
    return ctx.render(
        "flights/list.html",
        runs=rows,
        environment=environment,
        environments=environments,
        older=rows[-1]["id"] if len(rows) == 50 else None,
        active=any(r["status"] in flights.ACTIVE for r in rows),
        q=q,
        status=status,
        statuses=FLIGHT_RUN_STATUSES,
    )


@router.get("/runs/flights/{run_id}")
def show_past_flight_run(run_id: int, ctx: Operator) -> Response:
    """A run whose flight has been deleted. One whose flight is still here opens on the flight's own page."""
    run = ctx.conn.execute(
        "select r.*, u.display_name as requested_by_name, f.name as now_name, e.slug as now_slug,"
        " p.slug as project_slug from flight_runs r join projects p on p.id = r.project_id"
        " left join users u on u.id = r.requested_by left join flights f on f.id = r.flight_id"
        " left join environments e on e.id = f.environment_id where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None:
        raise NotFound()
    if run["now_name"]:
        url = flight_url({"name": run["now_name"]}, ctx.env_path(run["project_slug"], run["now_slug"]))
        return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)
    here = ctx.conn.execute(
        "select e.name, e.slug, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where e.project_id = %s and e.slug = %s",
        (run["project_id"], run["environment_slug"]),
    ).fetchone()
    return ctx.render(
        "flights/run.html",
        workflow=flight_charts.for_run(ctx.conn, "flight_runs", run, run["motherduck_flight_id"]),
        flight=None,
        environment_here=here,
        run=run,
        url=None,
        motherduck_url=None,
        finished=run["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
    )


def _flights_environment(conn: Conn, project: str, slug: str) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.raw_database is not null",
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


@scoped.post("/{slug}/schedule-reminders/dismiss")
def dismiss_schedule_reminders(project: str, slug: str, ctx: Operator) -> Response:
    """Stop reminding people to schedule the environment's new flights."""
    env = _flights_environment(ctx.conn, project, slug)
    ctx.conn.execute("update flights set remind_to_schedule = false where environment_id = %s", (env["id"],))
    return RedirectResponse(f"{ctx.env_path(project, slug)}#flights", status_code=303)


@scoped.post("/{slug}/preview")
def preview(project: str, slug: str, ctx: Operator) -> Response:
    """Say what a deploy would change, without changing anything."""
    env = _flights_environment(ctx.conn, project, slug)
    assert ctx.user is not None
    run_id = operations.preview_flights(ctx.conn, env["id"], ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@scoped.post("/{slug}/flights/{name}/delete")
def delete_flight(project: str, slug: str, name: str, ctx: Admin) -> Response:
    """Delete a flight the repository no longer has from MotherDuck. One still in the repository would only be
    deployed again, so it can't be deleted here."""
    flight = _flight(ctx.conn, project, slug, name)
    if flight["missing_since"] is None:
        raise NotFound()
    assert ctx.user is not None
    operations.delete_flight(ctx.conn, flight, ctx.user["id"])
    return RedirectResponse(
        f"{ctx.env_path(flight['project_slug'], flight['slug'])}#flights", status_code=303
    )


@scoped.post("/{slug}/left-behind/{left_id}/delete")
def delete_left_behind(project: str, slug: str, left_id: int, ctx: Admin) -> Response:
    """Delete from MotherDuck the copy of a flight that moved to another environment."""
    env = ctx.conn.execute(
        "select e.* from environments e join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()
    assert ctx.user is not None
    if env is None or not moves.delete_left_behind(ctx.conn, env, left_id, ctx.user["id"]):
        raise NotFound()
    return RedirectResponse(f"{ctx.env_path(project, slug)}#moved-flights", status_code=303)


@scoped.get("/{slug}/flights/{name}")
def show_flight(project: str, slug: str, name: str, ctx: Operator, edit: bool = False) -> Response:
    """The flight's page. With edit, its schedule becomes its form, to change it in place."""
    if not edit:
        return _flight_page(ctx, project, slug, name)
    schedule = flight_starts.schedule_of(ctx.conn, _flight(ctx.conn, project, slug, name)["id"])
    if schedule is None:
        raise NotFound()
    return _flight_page(
        ctx, project, slug, name, editing=True, form=schedules.form_for(schedule["cron"], "UTC")
    )


def _flight_page(
    ctx: Ctx,
    project: str,
    slug: str,
    name: str,
    *,
    editing: bool = False,
    form=None,
    errors=None,
    status: int = 200,
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    recent = ctx.conn.execute(
        "select * from flight_runs where flight_id = %s order by run_number is null desc,"
        " coalesce(started_at, created_at) desc, id desc limit 50",
        (flight["id"],),
    ).fetchall()
    moved = ctx.conn.execute(
        "select * from flight_moves where flight_id = %s order by moved_at desc", (flight["id"],)
    ).fetchall()
    flight_starts.add_to(ctx.conn, flight["environment_id"], [flight])
    return ctx.render(
        "flights/detail.html",
        flight=flight,
        runs=_with_moves(recent, moved),
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        motherduck_url=flights.app_url(flight["flight_id"]) if flight["flight_id"] else None,
        active=any(r["status"] in flights.ACTIVE for r in recent),
        recipients=recipients_for(ctx.conn, flight_id=flight["id"]),
        inherited_recipients=recipients_for(ctx.conn, environment_id=flight["environment_id"]),
        project_recipients=recipients_for(ctx.conn, project_id=flight["project_id"]),
        editing=editing,
        # MotherDuck's cron is in UTC, the only zone it reads.
        utc_only=True,
        weekdays=schedules.WEEKDAYS,
        frequencies=schedules.FREQUENCIES,
        hour_steps=schedules.HOUR_STEPS,
        minute_steps=schedules.MINUTE_STEPS,
        form=form or {},
        errors=errors or {},
        status_code=status,
    )


def _with_moves(recent: list[dict[str, Any]], moved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The flight's runs, newest first, with a row for each move between the ones before and after it. A move older
    than the runs shown is left out, unless they're all of them."""
    rows: list[dict[str, Any]] = []
    left = list(moved)
    for run in recent:
        at = run["started_at"] or run["created_at"]
        while left and left[0]["moved_at"] > at:
            rows.append({"move": left.pop(0)})
        rows.append(run)
    if len(recent) < 50:
        rows += [{"move": m} for m in left]
    return rows


def _schedule_page(flight: dict[str, Any], ctx: Ctx) -> Response:
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#schedule", status_code=303)


@scoped.post("/{slug}/flights/{name}/schedule")
async def set_flight_schedule(project: str, slug: str, name: str, ctx: Operator) -> Response:
    """Set the flight's schedule in MotherDuck, whether or not it has one."""
    flight = _flight(ctx.conn, project, slug, name)
    form_state, result = await _posted_schedule(ctx, timezone="UTC")
    assert ctx.user is not None
    try:
        if isinstance(result, ScheduleError):
            raise result
        operations.set_flight_schedule(ctx.conn, flight, result[0], ctx.user["id"])
    except ScheduleError as e:
        has_one = flight_starts.schedule_of(ctx.conn, flight["id"]) is not None
        return _flight_page(
            ctx,
            project,
            slug,
            name,
            editing=has_one,
            form=form_state,
            errors={"schedule": str(e)},
            status=422,
        )
    return _schedule_page(flight, ctx)


@scoped.post("/{slug}/flights/{name}/schedule/{action}")
def change_flight_schedule(
    project: str, slug: str, name: str, action: Literal["pause", "resume", "delete"], ctx: Operator
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    assert ctx.user is not None
    if action == "delete":
        operations.delete_flight_schedule(ctx.conn, flight, ctx.user["id"])
    else:
        operations.set_flight_schedule_enabled(ctx.conn, flight, action == "resume", ctx.user["id"])
    return _schedule_page(flight, ctx)


@scoped.post("/{slug}/flights/{name}/run")
def run_flight(project: str, slug: str, name: str, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    if flight["flight_id"] is None:
        # It moved here and hasn't been deployed yet, so MotherDuck has nothing to run.
        raise NotFound()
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
        workflow=flight_charts.for_run(ctx.conn, "flight_runs", run, run["motherduck_flight_id"]),
        flight=flight,
        run=run,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        motherduck_url=flights.app_url(run["motherduck_flight_id"], run["run_number"])
        if run["run_number"] and run["motherduck_flight_id"]
        else None,
        finished=run["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
    )


@scoped.post("/{slug}/flights/{name}/runs/{run_id}/cancel")
def cancel_flight_run(project: str, slug: str, name: str, run_id: int, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    run = _flight_run(ctx.conn, flight, run_id)
    assert ctx.user is not None
    operations.cancel_flight_run(ctx.conn, run["id"], ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)
