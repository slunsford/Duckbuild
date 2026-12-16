"""An environment's flights: deploying them, their pages, and their runs in MotherDuck."""

from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import (
    cadence,
    flight_charts,
    flight_starts,
    flights,
    moves,
    operations,
    prompts,
    runs,
    schedules,
    steps,
)
from duckbuild.db import Conn
from duckbuild.schedules import ScheduleError
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.routes_alerts import recipients_for
from duckbuild.web.routes_schedules import _posted_schedule

# The Deploy page's Flights tab, and the runs of flights that have been deleted.
router = APIRouter()
# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")

# The run of a job that started a flight run, by its number and project, for "Started by run #19".
JOB_RUN = (
    " (select j.number from runs j where j.id = {t}.job_run_id) as job_run_number,"
    " (select p.slug from runs j join projects p on p.id = j.project_id where j.id = {t}.job_run_id) as job_run_project"
)


FLIGHT_COLUMNS = (
    "f.*, e.name as environment_name, e.slug, p.flights_dir, p.slug as project_slug, p.name as project_name,"
    " (select number from runs where id = f.deployed_run_id) as deployed_run_number,"
    " e.project_id, p.repo_url,"
    " exists (select 1 from environment_state s where s.environment_id = e.id) as built,"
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
    found = moves.left_behind(conn, env)
    for left in found:
        left["moved_to"] = conn.execute(
            "select f.name, e.name as environment_name, e.slug, p.slug as project_slug from flights f"
            " join environments e on e.id = f.environment_id join projects p on p.id = e.project_id where f.id = %s",
            (left["moved_flight_id"],),
        ).fetchone()
    return found


@router.get("/flights")
def list_flights(ctx: Operator, environment: str | None = None) -> Response:
    """Every flight across the project's environments, with when it runs next and how it last went."""
    if not ctx.has_flights:
        # The tab is only there while the project has flights, e.g. after switching projects.
        return RedirectResponse("/runs", status_code=303)
    environments = ctx.conn.execute(
        "select id, slug, name, production from environments e where project_id = %s and active and (raw_database is not null"
        " or exists (select 1 from flights f where f.environment_id = e.id)) order by production desc, lower(name), id",
        (ctx.project_id,),
    ).fetchall()
    # Production's flights first, then each other environment's by name.
    rows = [
        f
        for e in environments
        if environment in (None, e["slug"])
        for f in environment_flights(ctx.conn, e["id"])
    ]
    for f in rows:
        f["url"] = flight_url(f, ctx.env_path(f["project_slug"], f["slug"]))
    deleted = ctx.conn.execute(
        "select distinct on (lower(flight_name), flight_name, environment_slug) id, status, flight_name,"
        " environment_slug, environment_name, coalesce(started_at, created_at) as last_run_at"
        " from flight_runs where project_id = %(p)s and flight_id is null"
        " and (%(env)s::text is null or environment_slug = %(env)s)"
        " order by lower(flight_name), flight_name, environment_slug, coalesce(started_at, created_at) desc, id desc",
        {"p": ctx.project_id, "env": environment},
    ).fetchall()
    for d in deleted:
        d["url"] = deleted_url(d)
    project = ctx.conn.execute("select flights_dir from projects where id = %s", (ctx.project_id,)).fetchone()
    assert project is not None
    return ctx.render(
        "flights/list.html",
        flights_dir=project["flights_dir"],
        flights=rows,
        deleted=deleted,
        environments=environments,
        environment=environment,
        active=any(f["last_status"] in flights.ACTIVE for f in rows),
    )


def deleted_url(run: dict[str, Any]) -> str:
    """The runs of a flight that has been deleted, by the names it and its environment had."""
    return f"/flights/deleted/{quote(run['environment_slug'], safe='')}/{quote(run['flight_name'], safe='')}"


@router.get("/flights/deleted/{environment}/{name}")
def show_deleted_flight(environment: str, name: str, ctx: Operator, skip: int = 0) -> Response:
    """The runs of a flight that's gone, or whose environment is, 50 at a time."""
    skip = max(skip, 0)
    rows = ctx.conn.execute(
        f"select *,{JOB_RUN.format(t='flight_runs')} from flight_runs"
        " where project_id = %s and flight_id is null and environment_slug = %s"
        " and flight_name = %s order by coalesce(started_at, created_at) desc, id desc limit 51 offset %s",
        (ctx.project_id, environment, name, skip),
    ).fetchall()
    if not rows:
        raise NotFound()
    return ctx.render(
        "flights/deleted.html",
        flight_name=name,
        environment_name=rows[0]["environment_name"],
        environment_here=_environment_here(ctx.conn, rows[0]),
        runs=rows[:50],
        url=deleted_url(rows[0]),
        older=skip + 50 if len(rows) > 50 else None,
    )


def _environment_here(conn: Conn, run: dict[str, Any]) -> dict[str, Any] | None:
    """The environment a run was in, if it's still here."""
    return conn.execute(
        "select e.name, e.slug, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where e.project_id = %s and e.slug = %s",
        (run["project_id"], run["environment_slug"]),
    ).fetchone()


@router.get("/runs/flights/{run_id}")
def show_past_flight_run(run_id: int, ctx: Operator) -> Response:
    """A run whose flight has been deleted. One whose flight is still here opens on the flight's own page."""
    run = ctx.conn.execute(
        f"select r.*,{JOB_RUN.format(t='r')}, u.display_name as requested_by_name, f.name as now_name, e.slug as now_slug,"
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
    return ctx.render(
        "flights/run.html",
        debug_prompt=prompts.for_flight_run(ctx.conn, run["id"], ctx.settings.base_url),
        workflow=flight_charts.for_run(ctx.conn, "flight_runs", run, run["motherduck_flight_id"]),
        flight=None,
        environment_here=_environment_here(ctx.conn, run),
        deleted_url=deleted_url(run),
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
        f"select r.*,{JOB_RUN.format(t='r')}, u.display_name as requested_by_name from flight_runs r"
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
    return RedirectResponse(runs.numbered(ctx.conn, run_id)["path"], status_code=303)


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
    return RedirectResponse(runs.numbered(ctx.conn, run_id)["path"], status_code=303)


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
    cadence_form=None,
    status: int = 200,
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    recent = ctx.conn.execute(
        f"select *,{JOB_RUN.format(t='flight_runs')} from flight_runs where flight_id = %s order by run_number is null desc,"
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
        build_command=steps.flight_command([flight["name"]], [flight["name"]]),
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
        cadence_form=cadence_form or _cadence_form(ctx.conn, flight),
        cadence_labels=cadence.LABELS,
        cadence_weekdays=cadence.WEEKDAYS,
        timezones=schedules.timezones(),
        status_code=status,
    )


def _cadence_form(conn: Conn, flight: dict[str, Any]) -> dict[str, str]:
    """The cadence as its form shows it. Without one yet, its time zone is that of a job that runs it, if any."""
    zone = flight["cadence_timezone"]
    if not flight["cadence"]:
        row = conn.execute(
            "select s.timezone from job_schedules s join jobs j on j.id = s.job_id"
            " where j.environment_id = %s order by s.id limit 1",
            (flight["environment_id"],),
        ).fetchone()
        zone = row["timezone"] if row else zone
    return {
        "every": flight["cadence"] or "",
        "from_hour": str(flight["cadence_from"]),
        "weekday": str(flight["cadence_weekday"]),
        "timezone": zone,
    }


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


@scoped.post("/{slug}/flights/{name}/cadence")
async def set_flight_cadence(project: str, slug: str, name: str, ctx: Operator) -> Response:
    """Set how often jobs run the flight."""
    flight = _flight(ctx.conn, project, slug, name)
    form = await ctx.request.form()
    sent = {k: str(form.get(k, "")) for k in ("every", "from_hour", "weekday", "timezone")}
    assert ctx.user is not None
    try:
        operations.set_flight_cadence(
            ctx.conn,
            flight,
            sent["every"] or None,
            int(sent["from_hour"]) if sent["from_hour"].isdigit() else -1,
            int(sent["weekday"]) if sent["weekday"].isdigit() else -1,
            sent["timezone"],
            ctx.user["id"],
        )
    except cadence.CadenceError as e:
        return _flight_page(
            ctx, project, slug, name, cadence_form=sent, errors={"cadence": str(e)}, status=422
        )
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}#cadence", status_code=303)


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
        debug_prompt=prompts.for_flight_run(ctx.conn, run["id"], ctx.settings.base_url),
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
