"""A flights environment's flights: deploying them, their pages, and their runs in MotherDuck."""

from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duckbuild import audit, flight_charts, flights, operations, schedules
from duckbuild.db import Conn
from duckbuild.schedules import ScheduleError
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.routes_alerts import recipients_for
from duckbuild.web.routes_schedules import _posted_schedule, blackouts_for, posted_blackout

# The Deploy page's Flights tab, at /runs/flights.
router = APIRouter()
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
    """The environment's flights, each with its schedules (see _with_schedules)."""
    return _with_schedules(
        conn,
        conn.execute(
            f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where f.environment_id = %s order by f.missing_since nulls first,"
            " lower(f.name)",
            (env_id,),
        ).fetchall(),
    )


def project_flights(conn: Conn, project_id: int | None) -> list[dict[str, Any]]:
    """The project's deployed flights, for the dashboard: production's first, then by environment and name. A
    flight the repository no longer has is left out, since it's only waiting to be deleted."""
    return _with_schedules(
        conn,
        conn.execute(
            f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where e.project_id = %s and f.missing_since is null"
            " order by e.production desc, lower(e.name), lower(f.name)",
            (project_id,),
        ).fetchall(),
    )


def _with_schedules(conn: Conn, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give each flight its schedules' descriptions, its next scheduled run, and whether to remind people to
    schedule it."""
    found: dict[int, list[dict[str, Any]]] = {}
    for s in conn.execute(
        "select flight_id, cron, timezone, enabled, in_motherduck, next_run_at from flight_schedules"
        " where flight_id = any(%s) order by id",
        ([f["id"] for f in rows],),
    ):
        found.setdefault(s["flight_id"], []).append(s)
    now = datetime.now(UTC)
    for f in rows:
        mine = found.get(f["id"], [])
        f["schedules"] = [
            {"description": schedules.describe(s["cron"]), "timezone": s["timezone"], "enabled": s["enabled"]}
            for s in mine
        ]
        # Duckbuild's scheduler keeps its next time; MotherDuck's is worked out the same way, in UTC.
        times = [
            schedules.next_run(s["cron"], "UTC", now) if s["in_motherduck"] else s["next_run_at"]
            for s in mine
            if s["enabled"]
        ]
        f["next_at"] = min((t for t in times if t is not None), default=None)
        f["remind"] = f["remind_to_schedule"] and not mine and f["missing_since"] is None
    return rows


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
    " or f.name ilike '%%' || w || '%%' or e.name ilike '%%' || w || '%%'"
    " or r.started_by ilike '%%' || w || '%%' or u.display_name ilike '%%' || w || '%%')"
)


@router.get("/runs/flights")
def list_flight_runs(
    ctx: Operator, environment: str | None = None, before: int | None = None, q: str = "", status: str = ""
) -> Response:
    """Every run of the project's flights, newest first, 50 at a time: in one environment, with a status, or whose
    number, flight, environment or starter has every word typed in the filter."""
    environments = ctx.conn.execute(
        "select slug, name, kind, production from environments where project_id = %s and kind = 'flights'"
        " order by production desc, name",
        (ctx.project_id,),
    ).fetchall()
    if not environments:
        # The tab is only there while the project has a flights environment, e.g. after switching projects.
        return RedirectResponse("/runs", status_code=303)
    status = status if status in FLIGHT_RUN_STATUSES else ""
    rows = ctx.conn.execute(
        "select r.*, f.name as flight_name, e.name as environment_name, e.slug, p.slug as project_slug"
        " from flight_runs r join flights f on f.id = r.flight_id join environments e on e.id = f.environment_id"
        " join projects p on p.id = e.project_id left join users u on u.id = r.requested_by"
        " where e.project_id = %(project)s and (%(env)s::text is null or e.slug = %(env)s)"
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
        r["flight_url"] = flight_url({"name": r["flight_name"]}, ctx.env_path(r["project_slug"], r["slug"]))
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


def _flight_schedules(conn: Conn, flight_id: int) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    return [
        {
            **s,
            "description": schedules.describe(s["cron"]),
            # Duckbuild's scheduler keeps its next time; MotherDuck's is worked out the same way, in UTC.
            "next_at": (schedules.next_run(s["cron"], "UTC", now) if s["in_motherduck"] else s["next_run_at"])
            if s["enabled"]
            else None,
        }
        for s in conn.execute("select * from flight_schedules where flight_id = %s order by id", (flight_id,))
    ]


def _in_motherduck(rows: list[dict[str, Any]], editing: int | None) -> dict[str, Any] | None:
    """The schedule in MotherDuck, unless it's the one being edited, so the box is off on the others."""
    return next((s for s in rows if s["in_motherduck"] and s["id"] != editing), None)


@scoped.get("/{slug}/flights/{name}")
def show_flight(project: str, slug: str, name: str, ctx: Operator, edit: int | None = None) -> Response:
    """The flight's page. With edit, that schedule becomes its form, to change it in place."""
    if edit is None:
        return _flight_page(ctx, project, slug, name)
    _, schedule = _flight_schedule(ctx, project, slug, name, edit)
    return _flight_page(ctx, project, slug, name, editing=edit, form=_schedule_form(schedule))


def _schedule_form(schedule: dict[str, Any]) -> dict[str, Any]:
    """A stored schedule as the picker's choices, with where it runs and what it was converted from."""
    form = schedules.form_for(schedule["cron"], schedule["timezone"])
    if schedule["in_motherduck"]:
        form["in_motherduck"] = "1"
        if schedule["from_cron"]:
            form |= {"from_cron": schedule["from_cron"], "from_timezone": schedule["from_timezone"]}
    return form


def _flight_page(
    ctx: Ctx,
    project: str,
    slug: str,
    name: str,
    *,
    editing: int | None = None,
    form=None,
    errors=None,
    status: int = 200,
) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    recent = ctx.conn.execute(
        "select * from flight_runs where flight_id = %s order by run_number desc nulls first, id desc limit 50",
        (flight["id"],),
    ).fetchall()
    rows = _flight_schedules(ctx.conn, flight["id"])
    return ctx.render(
        "flights/detail.html",
        flight=flight,
        runs=recent,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        motherduck_url=flights.app_url(flight["flight_id"]),
        active=any(r["status"] in flights.ACTIVE for r in recent),
        recipients=recipients_for(ctx.conn, flight_id=flight["id"]),
        inherited_recipients=recipients_for(ctx.conn, environment_id=flight["environment_id"]),
        project_recipients=recipients_for(ctx.conn, project_id=flight["project_id"]),
        schedules=rows,
        editing=editing,
        motherduck_taken=_in_motherduck(rows, editing),
        blackouts=blackouts_for(ctx.conn, "flight_blackouts", "flight_id", flight["id"]),
        **_picker_choices(),
        form=form or {},
        errors=errors or {},
        status_code=status,
    )


def _picker_choices() -> dict[str, Any]:
    return {
        "day_sets": schedules.DAY_SETS,
        "weekdays": schedules.WEEKDAYS,
        "frequencies": schedules.FREQUENCIES,
        "hour_steps": schedules.HOUR_STEPS,
        "minute_steps": schedules.MINUTE_STEPS,
        "timezones": schedules.timezones(),
    }


def _came_from(form: dict[str, Any], cron: str) -> tuple[str, str] | None:
    """The schedule a UTC one was converted from, if the form carries one and the times weren't changed since."""
    from_cron, from_timezone = form.get("from_cron", ""), form.get("from_timezone", "")
    if not (from_cron and from_timezone):
        return None
    try:
        return (from_cron, from_timezone) if schedules.to_utc(from_cron, from_timezone)[0] == cron else None
    except ScheduleError:
        return None


def _placed(
    form: dict[str, Any], cron: str, timezone: str, schedule: dict[str, Any] | None = None
) -> tuple[str, str, bool, tuple[str, str] | None]:
    """Where a submitted schedule runs, and its cron and zone there: one for MotherDuck is converted to UTC if the
    page's script didn't already, and one moved back to Duckbuild unchanged gets its own zone and times again."""
    if form.get("in_motherduck"):
        if timezone != "UTC":
            utc, _ = schedules.to_utc(cron, timezone)
            return utc, "UTC", True, (cron, timezone)
        return cron, timezone, True, _came_from(form, cron)
    if (
        schedule
        and schedule["in_motherduck"]
        and schedule["from_cron"]
        and (cron, timezone) == (schedule["cron"], schedule["timezone"])
    ):
        return schedule["from_cron"], schedule["from_timezone"], False, None
    return cron, timezone, False, None


@scoped.post("/{slug}/flights/{name}/schedules/convert")
async def convert_flight_schedule(project: str, slug: str, name: str, ctx: Operator) -> Response:
    """The picker again after Schedule in MotherDuck is checked or unchecked: in UTC once checked, and back in the zone
    it was converted from once unchecked, if the times weren't changed in between."""
    flight = _flight(ctx.conn, project, slug, name)
    data = await ctx.request.form()
    form: dict[str, Any] = {k: str(v) for k, v in data.items() if k != "days"}
    days = [str(d) for d in data.getlist("days")]
    editing = int(form["editing"]) if form.get("editing", "").isdigit() else None
    note = error = None
    try:
        cron = schedules.build_cron(form, days)
        timezone = form.get("timezone", "UTC").strip() or "UTC"
        if form.get("in_motherduck"):
            if timezone != "UTC":
                utc, note = schedules.to_utc(cron, timezone)
                form = schedules.form_for(utc, "UTC") | {
                    "in_motherduck": "1",
                    "from_cron": cron,
                    "from_timezone": timezone,
                }
        elif came_from := _came_from(form, cron):
            form = schedules.form_for(*came_from)
        else:
            form = {k: v for k, v in form.items() if k not in ("from_cron", "from_timezone")}
    except ScheduleError as e:
        error = str(e)
        form = {**form, "in_motherduck": ""}
    form.setdefault("days", days)
    rows = _flight_schedules(ctx.conn, flight["id"])
    return ctx.render(
        "flights/_schedule_picker.html",
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        form=form,
        editing=editing,
        motherduck_taken=_in_motherduck(rows, editing),
        conversion_note=note,
        conversion_error=error,
        **_picker_choices(),
    )


@scoped.post("/{slug}/flights/{name}/schedules")
async def add_flight_schedule(project: str, slug: str, name: str, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    form_state, result = await _posted_schedule(ctx)
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    try:
        if isinstance(result, ScheduleError):
            raise result
        cron, timezone, in_motherduck, came_from = _placed(form_state, result[0], result[1])
        assert ctx.user is not None
        operations.add_flight_schedule(
            ctx.conn, flight, cron, timezone, ctx.user["id"], in_motherduck=in_motherduck, came_from=came_from
        )
    except ScheduleError as e:
        return _flight_page(
            ctx, project, slug, name, form=form_state, errors={"schedule": str(e)}, status=422
        )
    return RedirectResponse(f"{url}#schedules", status_code=303)


@scoped.post("/{slug}/flights/{name}/schedules/{schedule_id}")
async def update_flight_schedule(
    project: str, slug: str, name: str, schedule_id: int, ctx: Operator
) -> Response:
    flight, schedule = _flight_schedule(ctx, project, slug, name, schedule_id)
    form_state, result = await _posted_schedule(ctx)
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    try:
        if isinstance(result, ScheduleError):
            raise result
        cron, timezone, in_motherduck, came_from = _placed(form_state, result[0], result[1], schedule)
        assert ctx.user is not None
        operations.update_flight_schedule(
            ctx.conn,
            schedule,
            cron,
            timezone,
            ctx.user["id"],
            in_motherduck=in_motherduck,
            came_from=came_from,
        )
    except ScheduleError as e:
        return _flight_page(
            ctx,
            project,
            slug,
            name,
            editing=schedule_id,
            form=form_state,
            errors={"schedule": str(e)},
            status=422,
        )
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
        workflow=flight_charts.for_run(ctx.conn, "flight_runs", run, flight["flight_id"]),
        flight=flight,
        run=run,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        motherduck_url=flights.app_url(flight["flight_id"], run["run_number"]) if run["run_number"] else None,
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
