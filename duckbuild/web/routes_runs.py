"""Jobs, and the runs they start."""

import re
import shlex
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from psycopg import errors
from psycopg.types.json import Jsonb

from duckbuild import (
    audit,
    diffs,
    flight_charts,
    flight_checks,
    flights,
    ingest,
    job_types,
    landings,
    operations,
    reconcile,
    reruns,
    run_artifacts,
    runs,
    schedules,
    steps,
)
from duckbuild.db import Conn
from duckbuild.web import ansi, health, results
from duckbuild.web.context import Admin, Ctx, NotFound, Operator, Viewer

router = APIRouter()
# Environment-scoped job pages, at /<project>/<environment>/…; included after the other routers.
scoped = APIRouter(prefix="/{project}")

JOB_FIELDS = operations.JOB_FIELDS
STEP_EXAMPLES = (
    "build",
    "build --select tag:daily",
    "build --select state:modified+",
    "seed",
    "source freshness",
    "test --select tag:critical",
    "run-operation grant_select",
    "docs generate",
)


def _environment(conn: Conn, project: str, slug: str, *, for_jobs: bool = False) -> dict[str, Any]:
    """An environment by its slugs. With for_jobs, only a dbt environment: a flights environment has no jobs."""
    env = conn.execute(
        "select e.*, p.slug as project_slug, p.name as project_name"
        " from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()
    if env is None or (for_jobs and env["kind"] != "dbt"):
        raise NotFound()
    return env


def _job(conn: Conn, job_id: int) -> dict[str, Any]:
    job = conn.execute(
        "select j.*, e.slug, e.project_id, p.slug as project_slug, p.name as project_name, e.name as environment_name, e.ref_kind::text as ref_kind,"
        " e.ref_name,"
        " d.name as defer_name,"
        " (select count(*) from job_schedules s where s.job_id = j.id) as schedule_total"
        " from jobs j join environments e on e.id = j.environment_id"
        " join projects p on p.id = e.project_id"
        " left join environments d on d.id = j.defer_environment_id where j.id = %s",
        (job_id,),
    ).fetchone()
    if job is None:
        raise NotFound()
    return job


def _other_environments(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """The environments a job can move to or defer to: its own project's dbt environments, since state is per dbt
    project and a flights environment has no jobs."""
    return conn.execute(
        "select e.id, e.slug, p.slug as project_slug, e.name, e.ref_kind::text as ref_kind, e.ref_name"
        " from environments e join projects p on p.id = e.project_id"
        " where e.project_id = %s and e.kind = 'dbt' order by e.production desc, e.name",
        (project_id,),
    ).fetchall()


def check_job(conn: Conn, project_id: int, values: dict[str, Any], errs: dict[str, Any]) -> None:
    """What validating a job needs the database for."""
    check_same_project(conn, project_id, values, errs)
    if "environment_id" not in errs:
        check_landed_flights(conn, values, errs)


def check_schedules_allowed(
    conn: Conn, job_id: int, values: dict[str, Any], errs: dict[str, Any], removing: list[int] | None = None
) -> None:
    """A CI or merge job starts from git, so one that has schedules can't become one until they're deleted.
    `removing` are schedules the same change deletes."""
    if job_types.takes_schedules(values):
        return
    if conn.execute(
        "select 1 from job_schedules where job_id = %s and not (id = any(%s)) limit 1",
        (job_id, [int(i) for i in removing or [] if isinstance(i, int)]),
    ).fetchone():
        errs["triggers"] = (
            "Delete its schedules first: a job that runs on pull requests or merges starts from git."
        )


def check_same_project(conn: Conn, project_id: int, values: dict[str, Any], errs: dict[str, Any]) -> None:
    """A job's environment and the one it defers to must be in its project: state and refs are per repository."""
    for key, message in (
        ("environment_id", "Choose an environment in this project."),
        ("defer_environment_id", "Defer to an environment in this project."),
    ):
        if (
            values[key] is not None
            and not conn.execute(
                "select 1 from environments where id = %s and project_id = %s and kind = 'dbt'",
                (values[key], project_id),
            ).fetchone()
        ):
            errs[key] = message


def landable_flights(
    conn: Conn, environment_id: int | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The flights environments a job's environment reads from, and their flights: what the job can watch. Each
    flight carries its environment's name, to tell apart flights of the same name when it reads several."""
    env = conn.execute("select * from environments where id = %s", (environment_id,)).fetchone()
    sources = ingest.all_read(conn, env) if env else []
    names = {f["id"]: f["name"] for f in sources}
    flights = conn.execute(
        "select id, name, missing_since, environment_id from flights where environment_id = any(%s)"
        " order by lower(name), id",
        (list(names),),
    ).fetchall()
    for f in flights:
        f["environment_name"] = names[f["environment_id"]] if len(sources) > 1 else None
    return sources, flights


def check_landed_flights(conn: Conn, values: dict[str, Any], errs: dict[str, Any]) -> None:
    """A job can only watch flights its environment reads the data of."""
    if not values["landed_flights"] or values.get("landed_all_flights"):
        return
    _, flights = landable_flights(conn, values["environment_id"])
    if not set(values["landed_flights"]) <= {f["id"] for f in flights}:
        errs["landed_flights"] = "Choose flights of the flights environment this environment reads from."


def validate_job(form, default_environment_id: int) -> tuple[dict[str, Any], dict[str, str]]:
    job_steps, step_errors = steps.parse_all([str(v) for v in form.getlist("steps")])
    environment_id = str(form.get("environment_id", default_environment_id))
    values: dict[str, Any] = {
        "environment_id": int(environment_id) if environment_id.isdigit() else None,
        "name": str(form.get("name", "")).strip(),
        "steps": job_steps,
        "enabled": form.get("enabled") == "on",
        "on_pull_request": form.get("on_pull_request") == "on",
        "on_merges_and_releases": form.get("on_merges_and_releases") == "on",
        "on_flights_landed": (
            form.get("landed_mode") if form.get("landed_mode") in ("each", "all") else "all"
        )
        if form.get("on_flights_landed") == "on"
        else None,
        "landed_wait_minutes": str(form.get("landed_wait_minutes", "2")).strip(),
        "landed_deadline_hours": str(form.get("landed_deadline_hours", "3")).strip(),
        "landed_window_minutes": str(form.get("landed_window_minutes", "120")).strip(),
        "landed_flights": [int(v) for v in form.getlist("landed_flights") if str(v).isdigit()],
        "landed_all_flights": form.get("landed_all_flights") == "on",
        "pr_isolation": "schema" if form.get("pr_isolation") == "schema" else "database",
        "diff_samples": str(form.get("diff_samples", "20")).strip(),
        # Only a CI job's form has the checkbox; any other job keeps the default.
        "diff_skip_time_columns": form.get("diff_skip_time_columns") == "on"
        or form.get("on_pull_request") != "on",
        "defer_environment_id": int(form["defer_environment_id"])
        if str(form.get("defer_environment_id", "")).isdigit()
        else None,
    }
    errs: dict[str, Any] = {}
    if values["environment_id"] is None:
        errs["environment_id"] = "Choose an environment."
    if not 1 <= len(values["name"]) <= 80:
        errs["name"] = "Between 1 and 80 characters."
    wait = values["landed_wait_minutes"]
    if wait.isdigit() and 0 <= int(wait) <= 1440:
        values["landed_wait_minutes"] = int(wait)
    else:
        values["landed_wait_minutes"] = 2
        if values["on_flights_landed"]:
            errs["landed_wait_minutes"] = "A number of minutes, from 0 to 1440."
    deadline = values["landed_deadline_hours"]
    if not deadline:
        values["landed_deadline_hours"] = None
    elif deadline.isdigit() and 1 <= int(deadline) <= 168:
        values["landed_deadline_hours"] = int(deadline)
    else:
        values["landed_deadline_hours"] = 3
        if values["on_flights_landed"] == "all":
            errs["landed_deadline_hours"] = (
                "A number of hours from 1 to 168, or empty to wait as long as it takes."
            )
    window = values["landed_window_minutes"]
    if window.isdigit() and 0 <= int(window) <= 1440:
        values["landed_window_minutes"] = int(window)
    else:
        values["landed_window_minutes"] = 120
        if values["on_flights_landed"]:
            errs["landed_window_minutes"] = "A number of minutes, from 0 to 1440."
    if values["on_pull_request"] + values["on_merges_and_releases"] + bool(values["on_flights_landed"]) > 1:
        errs["triggers"] = (
            "A job starts one way: on pull requests, on merges and releases, or when flights land. Make another"
            " job for each."
        )
    samples = values["diff_samples"]
    if samples.isdigit() and int(samples) <= 100:
        values["diff_samples"] = int(samples)
    else:
        values["diff_samples"] = 20
        if values["on_pull_request"]:
            errs["diff_samples"] = "A number of rows, from 0 to 100."
    if values["on_flights_landed"] and not values["landed_flights"] and not values["landed_all_flights"]:
        errs["landed_flights"] = "Choose at least one flight."
    if not job_steps:
        errs["steps"] = "Add at least one step."
    elif step_errors:
        errs["steps"] = "Fix the steps marked below."
        errs["step_errors"] = step_errors
    return values, errs


def _job_form(
    ctx: Ctx,
    env: dict[str, Any],
    job: dict[str, Any] | None,
    values,
    errs,
    status: int = 200,
    kind: str | None = None,
    choose: bool = False,
    schedule_form: dict[str, Any] | None = None,
):
    """The job form. `kind` decides which trigger it shows; a saved job's comes from its triggers.
    `choose` offers the type cards, on the New job form, before and after an error alike; picking another type
    starts that type's form afresh."""
    environments = _other_environments(ctx.conn, env["project_id"])
    chosen = next((e for e in environments if e["id"] == (values.get("environment_id") or env["id"])), env)
    kind = kind or (
        job_types.kind_of({**job, "ref_kind": chosen["ref_kind"]}) if job else job_types.SCHEDULED
    )
    source, flights = landable_flights(ctx.conn, values.get("environment_id") or env["id"])
    if job and "landed_flights" not in values:
        values = {
            **values,
            "landed_flights": [
                r["flight_id"]
                for r in ctx.conn.execute("select flight_id from job_flights where job_id = %s", (job["id"],))
            ],
        }
    return ctx.render(
        "jobs/form.html",
        env=env,
        job=job,
        tab="settings",
        job_kind=kind,
        job_choices=job_types.CHOICES if choose else [],
        values=values,
        form=schedule_form or {},
        errors=errs,
        examples=STEP_EXAMPLES,
        environments=environments,
        job_environment=values.get("environment_id") or env["id"],
        flights_sources=source,
        landable=flights,
        status_code=status,
        **_picker(),
    )


def _picker() -> dict[str, Any]:
    """What the schedule picker needs; the New job form shows it and so does a job's Schedule tab."""
    return {
        "weekdays": schedules.WEEKDAYS,
        "frequencies": schedules.FREQUENCIES,
        "hour_steps": schedules.HOUR_STEPS,
        "minute_steps": schedules.MINUTE_STEPS,
        "timezones": schedules.timezones(),
    }


# Jobs


@router.get("/jobs")
def list_jobs(ctx: Operator, environment: str | None = None) -> Response:
    """Every job across environments, with when it runs next and how it last went."""
    rows = ctx.conn.execute(
        "select j.id, j.name, j.enabled, j.schedules_paused, j.alert_state, j.on_pull_request, j.on_merges_and_releases, j.on_flights_landed, e.ref_kind::text as ref_kind, e.slug, p.slug as project_slug, e.name as environment_name,"
        " (select min(s.next_run_at) from job_schedules s where s.job_id = j.id and s.enabled"
        "  and not j.schedules_paused) as next_run_at,"
        " (select count(*) from job_schedules s where s.job_id = j.id and s.enabled) as schedule_count,"
        " last.id as last_id, last.status as last_status, last.finished_at as last_finished"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " left join lateral (select id, status::text as status, finished_at from runs r where r.job_id = j.id"
        "   order by r.id desc limit 1) last on true"
        " where (%(env)s::text is null or e.slug = %(env)s) and e.project_id = %(project)s"
        " order by e.name, j.name",
        {"env": environment, "project": ctx.project_id},
    ).fetchall()
    environments = ctx.conn.execute(
        "select slug, name, kind, production from environments where project_id = %s and kind = 'dbt' order by production desc, name",
        (ctx.project_id,),
    ).fetchall()
    return ctx.render("jobs/list.html", jobs=rows, environments=environments, environment=environment)


@router.get("/jobs/new")
def new_job_anywhere(ctx: Admin, environment: str | None = None) -> Response:
    """The Deploy page's New job button: the form, starting on the filtered environment, else production, else the
    first one."""
    row = ctx.conn.execute(
        "select slug from environments where project_id = %s and kind = 'dbt'"
        " order by (slug = %s) desc, production desc, name limit 1",
        (ctx.project_id, environment),
    ).fetchone()
    if row is None or ctx.project is None:
        return RedirectResponse(ctx.environments_path(), status_code=303)
    return RedirectResponse(f"{ctx.env_path(ctx.project['slug'], row['slug'])}/jobs/new", status_code=303)


@scoped.get("/{slug}/jobs/new")
def new_job(project: str, slug: str, ctx: Admin, type: str | None = None) -> Response:
    env = _environment(ctx.conn, project, slug, for_jobs=True)
    kind = job_types.fitting(job_types.normalize(type), env)
    values = job_types.starting_values(kind, env)
    return _job_form(ctx, env, None, values, {}, kind=kind, choose=True)


@scoped.post("/{slug}/jobs")
async def create_job(project: str, slug: str, ctx: Admin) -> Response:
    env = _environment(ctx.conn, project, slug, for_jobs=True)
    form = await ctx.request.form()
    values, errs = validate_job(form, env["id"])
    check_job(ctx.conn, env["project_id"], values, errs)
    # A merge or release is whichever the chosen environment gets, so the form shows that one again.
    chosen = ctx.conn.execute(
        "select ref_kind::text as ref_kind from environments where id = %s",
        (values.get("environment_id") or env["id"],),
    ).fetchone()
    kind = (
        job_types.kind_of({**values, "ref_kind": chosen["ref_kind"] if chosen else env["ref_kind"]})
        if job_types.has_triggers(values)
        else job_types.normalize(str(form.get("job_type", "")))
    )
    # What the schedule picker posted, to show again if the form has errors; its days are a list.
    days = [str(d) for d in form.getlist("days")]
    picked = {k: str(v) for k, v in form.items() if k != "days"}
    schedule_form: dict[str, Any] = {**picked, "days": days}
    schedule = None
    if form.get("add_schedule") == "on" and job_types.takes_schedules(values):
        try:
            cron = schedules.build_cron(picked, days)
            timezone = picked.get("timezone", "").strip()
            schedules.zone(timezone)
            next_at = schedules.next_run(cron, timezone, datetime.now(UTC))
            if next_at is None:
                raise schedules.ScheduleError("That schedule never runs.")
            schedule = (cron, timezone, next_at)
        except schedules.ScheduleError as e:
            errs["schedule"] = str(e)
    job_id = None
    if not errs:
        assert ctx.user is not None
        try:
            with ctx.conn.transaction():
                job_id = operations.create_job(
                    ctx.conn, values, schedule, ctx.user["id"], environment_slug=slug
                )
        except errors.UniqueViolation:
            errs["name"] = "This environment already has a job with that name."
        except errors.ForeignKeyViolation:
            errs["environment_id"] = "Choose an environment."
    if errs:
        return _job_form(
            ctx, env, None, values, errs, 422, kind=kind, choose=True, schedule_form=schedule_form
        )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/jobs/{job_id}/settings")
def edit_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    return _job_form(ctx, _environment(ctx.conn, job["project_slug"], job["slug"]), job, job, {})


@router.post("/jobs/{job_id}")
async def update_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    env = _environment(ctx.conn, job["project_slug"], job["slug"])
    values, errs = validate_job(await ctx.request.form(), job["environment_id"])
    check_job(ctx.conn, env["project_id"], values, errs)
    check_schedules_allowed(ctx.conn, job["id"], values, errs)
    if not errs:
        assert ctx.user is not None
        try:
            with ctx.conn.transaction():
                operations.update_job(ctx.conn, job, values, ctx.user["id"])
        except errors.UniqueViolation:
            errs["name"] = "The environment already has a job with that name."
        except errors.ForeignKeyViolation:
            errs["environment_id"] = "Choose an environment."
    if errs:
        return _job_form(ctx, env, job, values, errs, 422)
    return RedirectResponse(f"/jobs/{job_id}/settings", status_code=303)


@router.post("/jobs/{job_id}/delete")
def delete_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    ctx.conn.execute("delete from jobs where id = %s", (job_id,))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "job.delete", "job", job_id, {"name": job["name"]})
    return RedirectResponse(f"{ctx.env_path(job['project_slug'], job['slug'])}#jobs", status_code=303)


@router.post("/jobs/{job_id}/run")
def run_job(job_id: int, ctx: Operator) -> Response:
    _job(ctx.conn, job_id)
    assert ctx.user is not None
    run_id = operations.start_job(ctx.conn, job_id, ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


# Runs

RUN_COLUMNS = (
    "r.id, r.status::text as status, r.trigger, r.git_ref, r.git_sha,"
    " (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id"
    " order by s.args[1] = 'deps', s.position limit 1)"
    " as first_step,"
    " (select count(*) from run_steps s where s.run_id = r.id) as step_count,"
    " r.queued_at, r.started_at, r.finished_at, r.exit_code, r.error, r.cancel_requested, r.defer_run_id,"
    " r.kind, r.pr_number, r.schema_override, r.database_override,"
    " (select p.url from pull_requests p where p.project_id = r.project_id and p.number = r.pr_number) as pr_url,"
    " r.dbt_version, r.duckdb_version, e.slug, pr.slug as project_slug, pr.repo_url, e.name as environment_name,"
    " e.ref_kind::text as ref_kind, e.ref_name, e.id as environment_id, e.project_id,"
    " j.id as job_id, j.name as job_name,"
    " u.display_name as triggered_by_name"
)
RUN_FROM = (
    " from runs r join environments e on e.id = r.environment_id join projects pr on pr.id = e.project_id"
    " left join jobs j on j.id = r.job_id left join users u on u.id = r.triggered_by"
)


RUN_STATUSES = {
    "queued": "Queued",
    "running": "Running",
    "success": "Succeeded",
    "failed": "Failed",
    "error": "Error",
    "cancelled": "Cancelled",
    "blocked": "Blocked",
}

# What the filter on the runs list matches each word against: the run's number (with or without #), its pull
# request's, its job, environment, first step and kind, the commit it built or its ref, and who started it.
RUN_MATCHES = (
    "(ltrim(w, '#') in (r.id::text, r.pr_number::text)"
    " or j.name ilike '%%' || w || '%%' or e.name ilike '%%' || w || '%%'"
    " or (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id and s.position = 1)"
    "  ilike '%%' || w || '%%'"
    " or r.kind ilike '%%' || w || '%%' or r.git_sha ilike w || '%%' or r.git_ref ilike '%%' || w || '%%'"
    " or u.display_name ilike '%%' || w || '%%')"
)


@router.get("/runs")
def list_runs(
    ctx: Operator, environment: str | None = None, before: int | None = None, q: str = "", status: str = ""
) -> Response:
    """The project's runs, newest first, 50 at a time: in one environment, with a status, or whose number, job,
    environment, commit or starter has every word typed in the filter."""
    words = q.split()
    status = status if status in RUN_STATUSES else ""
    rows = ctx.conn.execute(
        f"select {RUN_COLUMNS} {RUN_FROM}"
        " where (%(env)s::text is null or e.slug = %(env)s) and e.project_id = %(project)s"
        " and (%(before)s::bigint is null or r.id < %(before)s)"
        " and (%(status)s = '' or r.status::text = %(status)s)"
        # A run without a pull request, a commit or a starter has nulls there, which must count as no match.
        f" and not exists (select 1 from unnest(%(words)s::text[]) w where not coalesce({RUN_MATCHES}, false))"
        " order by r.id desc limit 50",
        {"env": environment, "before": before, "project": ctx.project_id, "status": status, "words": words},
    ).fetchall()
    older = rows[-1]["id"] if len(rows) == 50 else None
    # Every environment that runs: dbt ones, and the flights ones whose runs come later. A local one never runs.
    environments = ctx.conn.execute(
        "select slug, name, kind, production from environments where project_id = %s and kind <> 'local' order by production desc, name",
        (ctx.project_id,),
    ).fetchall()
    return ctx.render(
        "runs/list.html",
        runs=rows,
        environment=environment,
        environments=environments,
        older=older,
        q=q,
        status=status,
        statuses=RUN_STATUSES,
    )


def _run(conn: Conn, run_id: int) -> dict[str, Any]:
    run = conn.execute(f"select {RUN_COLUMNS} {RUN_FROM} where r.id = %s", (run_id,)).fetchone()
    if run is None:
        raise NotFound()
    return run


def _diff_save(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """Whether the run's diff can be saved to MotherDuck, and the latest save's run and where it went."""
    row = conn.execute(
        "select d.save_run_id, d.saved_to, d.saved_tables, r.status::text as status from data_diffs d"
        " left join runs r on r.id = d.save_run_id where d.run_id = %s",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    return {**row, "blocker": diffs.save_blocker(conn, run_id)}


def _landed(ctx: Ctx, run_id: int) -> dict[str, Any] | None:
    """What the run took in, with each flight's page for linking."""
    landed = landings.for_run(ctx.conn, run_id)
    for flight in landed["flights"] if landed else []:
        env_path = ctx.env_path(flight["project_slug"], flight["environment_slug"])
        flight["url"] = f"{env_path}/flights/{quote(flight['name'], safe='')}"
    return landed


def _steps(conn: Conn, run_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select position, args, status::text as status, exit_code, started_at, finished_at, node_total"
        " from run_steps where run_id = %s order by position",
        (run_id,),
    ).fetchall()


def _results(conn: Conn, run_id: int, run_steps: list[dict[str, Any]]) -> dict[str, Any]:
    """The results panel's context: node results grouped for the page, and how many there are.

    While a step runs, also how far along it is, counted as dbt's log does: without ephemeral models (no-op)."""
    nodes = conn.execute(
        "select step, unique_id, resource_type, status, execution_time, message, failures from run_nodes"
        " where run_id = %s order by step, unique_id",
        (run_id,),
    ).fetchall()
    running = next((s for s in run_steps if s["status"] == "running" and s["node_total"]), None)
    return {
        "progress": {
            "done": sum(n["step"] == running["position"] and n["status"] != "no-op" for n in nodes),
            "total": running["node_total"],
        }
        if running
        else None,
        "buckets": results.group(nodes, {s["position"]: shlex.join(s["args"]) for s in run_steps}),
        "result_total": len(nodes),
    }


def _flight_runs(ctx: Ctx, run_id: int) -> list[dict[str, Any]]:
    """The flights a deploy ran, or a flights check ran or found already run, with what its page says about each."""
    conn = ctx.conn
    deployed = conn.execute(
        "select x.id, x.status, x.error, f.name, e.slug, p.slug as project from flight_runs x"
        " join flights f on f.id = x.flight_id join environments e on e.id = f.environment_id"
        " join projects p on p.id = e.project_id where x.deploy_run_id = %s order by x.id",
        (run_id,),
    ).fetchall()
    if deployed:
        return [
            {
                "name": r["name"],
                "run": {"id": r["id"], "status": r["status"]},
                "notes": [r["error"]] if r["error"] else [],
                "url": f"{ctx.env_path(r['project'], r['slug'])}/flights/{quote(r['name'], safe='')}/runs/{r['id']}",
            }
            for r in deployed
        ]
    row = conn.execute("select flights_report from runs where id = %s", (run_id,)).fetchone()
    report = row["flights_report"] if row else None
    if report is None:
        # Still going: the runs it has started, with what's known of them.
        started = conn.execute(
            "select * from pull_request_flight_runs where run_id = %s order by id", (run_id,)
        ).fetchall()
        return [
            {
                "name": r["name"],
                "run": {"id": r["id"], "status": flight_checks.shown_status(r)},
                "notes": [],
                "url": f"/runs/{run_id}/flights/{r['id']}",
            }
            for r in started
        ]
    return [
        {
            "name": f["name"],
            "run": f["run"],
            "notes": flight_checks.notes(f["run"]) or ([f["run"]["error"]] if f["run"].get("error") else []),
            "url": f"/runs/{f['run']['check_run']}/flights/{f['run']['id']}" if "id" in f["run"] else None,
        }
        for f in report["flights"]
        if f.get("run")
    ]


@router.get("/runs/{run_id}/flights/{flight_run_id}")
def show_pr_flight_run(run_id: int, flight_run_id: int, ctx: Operator) -> Response:
    """A pull request's run of a flight, from the check that ran it."""
    row = ctx.conn.execute(
        "select x.*, exists (select 1 from pull_request_flights p where p.flight_id = x.flight_id) as deployed"
        " from pull_request_flight_runs x where x.id = %s and x.run_id = %s",
        (flight_run_id, run_id),
    ).fetchone()
    if row is None:
        raise NotFound()
    return ctx.render(
        "runs/flight.html",
        run={**_run(ctx.conn, run_id), "log": row["log"], "log_truncated": row["log_truncated"]},
        flight_run=row,
        status=flight_checks.shown_status(row),
        f=next((f for f in _flight_runs(ctx, run_id) if f["run"].get("id") == flight_run_id), None),
        # Closing the pull request deletes its flights, and their pages with them.
        motherduck_url=flights.app_url(row["flight_id"], row["run_number"]) if row["deployed"] else None,
        finished=row["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
        workflow=flight_charts.for_run(ctx.conn, "pull_request_flight_runs", row, row["flight_id"]),
    )


@router.get("/runs/{run_id}")
def show_run(run_id: int, ctx: Viewer) -> Response:
    if not ctx.can("operator"):
        # Viewers see BI runs as a summary, and nothing else exists for them.
        if not health.can_see_run(ctx.conn, run_id):
            raise NotFound()
        return ctx.render(
            "runs/summary.html",
            run=_run(ctx.conn, run_id),
            summary=health.run_summary(ctx.conn, run_id),
            landed=landings.for_run(ctx.conn, run_id),
        )
    run = _run(ctx.conn, run_id)
    lines = ctx.conn.execute(
        "select seq, line from run_logs where run_id = %s order by seq", (run_id,)
    ).fetchall()
    run_steps = _steps(ctx.conn, run_id)
    return ctx.render(
        "runs/detail.html",
        run=run,
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else 0,
        **_results(ctx.conn, run_id, run_steps),
        steps=[
            {**s, "command": shlex.join(s["args"]), "short": " ".join(landings.shortened(s["args"]) or [])}
            for s in run_steps
        ],
        flight_runs=_flight_runs(ctx, run_id),
        landed=_landed(ctx, run_id),
        # A diff holds rows of the data itself, so it's for operators and admins, not viewers.
        diff=diffs.load(ctx.conn, run_id),
        diff_save=_diff_save(ctx.conn, run_id),
        artifacts=run_artifacts.listing(ctx.settings.artifacts_dir, run_id),
        finished=run["status"] in runs.FINISHED,
        can_rerun=reruns.blocker(ctx.conn, run_id) is None,
        blocked=_blocked(ctx.conn, run) if run["status"] == "blocked" else None,
    )


@router.get("/runs/{run_id}/artifacts/{path:path}")
def download_artifact(run_id: int, path: str, ctx: Operator) -> Response:
    """One of a run's kept artifacts, as a download. Paths that lead out of the run's directory aren't found."""
    _run(ctx.conn, run_id)
    found = run_artifacts.resolve(ctx.settings.artifacts_dir, run_id, path)
    if found is None:
        raise NotFound()
    media = "application/json" if found.suffix == ".json" else "application/octet-stream"
    name = f"run-{run_id}-{path.replace('/', '-')}"
    return FileResponse(
        found,
        media_type=media,
        filename=name,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


@router.get("/runs/{run_id}/results/detail")
def result_detail(run_id: int, step: int, node: str, ctx: Operator) -> Response:
    """One result's facts, loaded when its row is opened."""
    row = ctx.conn.execute(
        "select step, unique_id, resource_type, status, execution_time, message, failures, detail"
        " from run_nodes where run_id = %s and step = %s and unique_id = %s",
        (run_id, step, node),
    ).fetchone()
    if row is None:
        raise NotFound()
    run_steps = ctx.conn.execute(
        "select position, args from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    here = next((s for s in run_steps if s["position"] == step), None)
    # Only worth saying when there's more than one step to tell apart, and as the command, not a number.
    step_command = shlex.join(here["args"]) if here and len(run_steps) > 1 else None
    return ctx.render(
        "runs/_result_detail.html", n=row, step_command=step_command, **results.detail_view(row)
    )


@router.get("/runs/{run_id}/log.txt")
def download_log(run_id: int, ctx: Operator) -> Response:
    """The whole log as a plain text file, in order and without color codes. Works while the run is going."""
    run = _run(ctx.conn, run_id)
    rows = ctx.conn.execute("select line from run_logs where run_id = %s order by seq", (run_id,)).fetchall()
    text = "".join(f"{ansi.strip(row['line'])}\n" for row in rows)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", run["job_name"] or "dbt").strip("-") or "dbt"
    return PlainTextResponse(
        text,
        headers={
            "Content-Disposition": f'attachment; filename="{name}-run-{run_id}.log"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/runs/{run_id}/log")
def run_log(run_id: int, ctx: Operator, after: int = 0, results_seen: int = 0) -> Response:
    """New log lines since `after`, for the live log, and the results panel again once more results are in
    than the page has (`results_seen`). Reloads the page once the run finishes."""
    run = _run(ctx.conn, run_id)
    lines = ctx.conn.execute(
        "select seq, line from run_logs where run_id = %s and seq > %s order by seq limit 2000",
        (run_id, after),
    ).fetchall()
    finished = run["status"] in runs.FINISHED
    if finished and len(lines) < 2000:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    count = ctx.conn.execute("select count(*) as n from run_nodes where run_id = %s", (run_id,)).fetchone()
    total = count["n"] if count else 0
    panel = _results(ctx.conn, run_id, _steps(ctx.conn, run_id)) if total != results_seen else {}
    return ctx.render(
        "runs/_log_update.html",
        run=run,
        flight_runs=_flight_runs(ctx, run_id) if run["kind"] in ("flights_check", "deploy") else [],
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else after,
        **(panel or {"result_total": total}),
    )


@router.post("/runs/{run_id}/diff/save")
def save_diff(run_id: int, ctx: Operator) -> Response:
    """Write the run's data diff to MotherDuck, beside the pull request's build, to dig into there."""
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    try:
        save_run = operations.save_diff(ctx.conn, run_id, ctx.user["id"])
    except operations.CantSave as e:
        return PlainTextResponse(str(e), status_code=409)
    return RedirectResponse(f"/runs/{save_run}", status_code=303)


# A blocked run: what's missing, and the reconcile operations that fix it


def _fix_plan(conn: Conn, run_id: int, lock: bool = False) -> dict[str, Any] | None:
    """The latest reconcile plan read for a blocked run."""
    return conn.execute(
        "select p.*, p.read_at < now() - %s::interval as expired, a.display_name as applied_by_name"
        " from reconcile_plans p left join users a on a.id = p.applied_by where p.run_id = %s"
        " order by p.id desc limit 1" + (" for update of p" if lock else ""),
        (f"{reconcile.APPLY_WITHIN_MINUTES} minutes", run_id),
    ).fetchone()


def _run_environment(conn: Conn, run: dict[str, Any]) -> dict[str, Any] | None:
    """The run's environment as reconcile sees it, with what it owns and attaches."""
    envs = reconcile.load_environments(conn, run["project_id"])
    return next((e for e in envs if e["id"] == run["environment_id"]), None)


def _blocked(conn: Conn, run: dict[str, Any]) -> dict[str, Any]:
    """What the blocked run's page shows: its plan's state, and from it what fixes this environment."""
    plan = _fix_plan(conn, run["id"])
    env = _run_environment(conn, run)
    fix = reconcile.fix(plan, env) if plan and env else {"operations": [], "findings": []}
    if plan is None:
        state = "none"
    elif plan["status"] in ("requested", "reading"):
        state = "reading"
    elif plan["status"] in ("apply_requested", "applying"):
        state = "applying"
    elif plan["status"] == "superseded" or (plan["status"] == "ready" and plan["expired"]):
        state = "out_of_date"
    else:
        state = plan["status"]  # ready, applied or failed
    return {"plan": plan, "state": state, "active": state in ("reading", "applying"), **fix}


@router.get("/runs/{run_id}/fix")
def blocked_partial(run_id: int, ctx: Operator) -> Response:
    """The blocked panel alone, polled while the plan is read or applied. Once the fix is applied and the run
    started again, goes to the new run."""
    run = _run(ctx.conn, run_id)
    blocked = _blocked(ctx.conn, run)
    if blocked["plan"] and blocked["plan"]["rerun_id"]:
        return HTMLResponse("", headers={"HX-Redirect": f"/runs/{blocked['plan']['rerun_id']}"})
    return ctx.render("runs/_blocked.html", run=run, blocked=blocked)


@router.post("/runs/{run_id}/fix")
def apply_fix(run_id: int, ctx: Operator) -> Response:
    """Apply what fixes a blocked run, only operations that add, then run it again."""
    run = _run(ctx.conn, run_id)
    assert ctx.user is not None
    plan = _fix_plan(ctx.conn, run_id, lock=True)
    if run["status"] != "blocked" or plan is None or plan["status"] != "ready" or plan["expired"]:
        return RedirectResponse(f"/runs/{run_id}", status_code=303)
    env = _run_environment(ctx.conn, run)
    chosen = {o["id"] for o in reconcile.fix(plan, env)["operations"]} if env else set()
    if not chosen:
        return RedirectResponse(f"/runs/{run_id}", status_code=303)
    ops = plan["operations"]
    for o in ops:
        o["selected"] = o["id"] in chosen
    ctx.conn.execute(
        "update reconcile_plans set status = 'apply_requested', applied_by = %s, applied_at = now(),"
        " rerun_by = %s, operations = %s where id = %s",
        (ctx.user["id"], ctx.user["id"], Jsonb(ops), plan["id"]),
    )
    ctx.conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "reconcile.apply",
        "reconcile_plan",
        plan["id"],
        {"operations": [o["summary"] for o in ops if o["selected"]], "run": run_id},
    )
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/runs/{run_id}/fix/check")
def check_fix(run_id: int, ctx: Operator) -> Response:
    """Read the project's plan again for a blocked run, when the last one is out of date or failed."""
    run = _run(ctx.conn, run_id)
    assert ctx.user is not None
    if run["status"] == "blocked":
        plan_id = reconcile.request(ctx.conn, run["project_id"], "check", ctx.user["id"])
        if plan_id is not None:
            ctx.conn.execute("update reconcile_plans set run_id = %s where id = %s", (run_id, plan_id))
            audit.record(ctx.conn, ctx.user["id"], "reconcile.check", "run", run_id)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: int, ctx: Operator) -> Response:
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    operations.cancel_run(ctx.conn, run_id, ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/runs/{run_id}/rerun")
def rerun(run_id: int, ctx: Operator) -> Response:
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    try:
        new_id = operations.rerun(ctx.conn, run_id, ctx.user["id"])
    except operations.CantRerun as e:
        return PlainTextResponse(str(e), status_code=409)
    return RedirectResponse(f"/runs/{new_id}", status_code=303)
