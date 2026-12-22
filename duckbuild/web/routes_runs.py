"""Jobs, and the runs they start."""

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from psycopg import errors
from psycopg.types.json import Jsonb

from duckbuild import (
    audit,
    checks,
    diffs,
    flight_charts,
    flight_checks,
    flights,
    ingest,
    job_types,
    landings,
    operations,
    prompts,
    reconcile,
    reruns,
    run_artifacts,
    runs,
    schedules,
    selection,
    steps,
)
from duckbuild.db import Conn
from duckbuild.web import ansi, health, results, routes_dives, timeline
from duckbuild.web.context import Admin, Ctx, NotFound, Operator, Viewer

router = APIRouter()
# Environment-scoped job pages, at /<project>/<environment>/…; included after the other routers.
scoped = APIRouter(prefix="/{project}")
# A run's pages, at /<project>/runs/<number>; included before the other project-scoped routers.
numbered = APIRouter(prefix="/{project}/runs/{number}")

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


def _environment(conn: Conn, project: str, slug: str) -> dict[str, Any]:
    """An environment by its slugs."""
    env = conn.execute(
        "select e.*, p.slug as project_slug, p.name as project_name"
        " from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


def _job(conn: Conn, job_id: int) -> dict[str, Any]:
    job = conn.execute(
        "select j.*, e.slug, e.project_id, p.slug as project_slug, p.name as project_name, e.name as environment_name, e.ref_kind::text as ref_kind,"
        " e.active as environment_active,"
        " e.ref_name,"
        " (select count(*) from job_schedules s where s.job_id = j.id) as schedule_total"
        " from jobs j join environments e on e.id = j.environment_id"
        " join projects p on p.id = e.project_id where j.id = %s",
        (job_id,),
    ).fetchone()
    if job is None:
        raise NotFound()
    # Forms and pages show each step as a line.
    return {**job, "steps": steps.lines(job["steps"])}


def _other_environments(conn: Conn, project_id: int, current: int) -> list[dict[str, Any]]:
    """The environments a job can move to: its own project's active ones, and the one it's in."""
    return conn.execute(
        "select e.id, e.slug, p.slug as project_slug, e.name, e.ref_kind::text as ref_kind, e.ref_name,"
        " e.target_database, e.raw_database"
        " from environments e join projects p on p.id = e.project_id"
        " where e.project_id = %s and (e.active or e.id = %s) order by e.production desc, e.name",
        (project_id, current),
    ).fetchall()


def kept(values: dict[str, Any]) -> dict[str, Any]:
    """A job's values with its steps as it keeps them."""
    return {**values, "steps": [steps.record(line) for line in values["steps"]]}


def check_job(
    conn: Conn,
    project_id: int,
    values: dict[str, Any],
    errs: dict[str, Any],
    job: dict[str, Any] | None = None,
) -> None:
    """What validating a job needs the database for. `job` is the saved one, when it's being changed."""
    check_same_project(conn, project_id, values, errs)
    if "environment_id" not in errs and "steps" not in errs:
        env = conn.execute("select * from environments where id = %s", (values["environment_id"],)).fetchone()
        problem = steps.problem(values["steps"], env) if env else None
        if problem is None and values["on_pull_request"]:
            problem = steps.pull_request_problem(values["steps"])
        if problem:
            errs["steps"] = problem
        # One that already is a CI job there can still be changed, or moved to where it belongs.
        was = job is not None and job["on_pull_request"] and job["environment_id"] == values["environment_id"]
        if env and values["on_pull_request"] and not was and not job_types.takes_pull_requests(env):
            errs["environment_id"] = "A CI job needs an environment that follows a branch."
    # Building only what landed takes raw data to land in.
    if values["landed_only"] and (
        "environment_id" in errs or not reads_flights(conn, values["environment_id"])
    ):
        values["landed_only"] = False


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
    """A job's environment must be in its project."""
    if (
        values["environment_id"] is not None
        and not conn.execute(
            "select 1 from environments where id = %s and project_id = %s",
            (values["environment_id"], project_id),
        ).fetchone()
    ):
        errs["environment_id"] = "Choose an environment in this project."


def reads_flights(conn: Conn, environment_id: int | None) -> bool:
    """Whether an environment reads raw data, so its scheduled jobs can build what landed."""
    env = conn.execute("select * from environments where id = %s", (environment_id,)).fetchone()
    return bool(env and ingest.all_read(conn, env))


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
        # Only a scheduled job builds what landed; it keeps building other sources unless told not to.
        "landed_only": form.get("landed_only") == "on"
        and form.get("on_pull_request") != "on"
        and form.get("on_merges_and_releases") != "on",
        "other_sources": form.get("other_sources") == "on" or form.get("landed_only") != "on",
        "pr_isolation": "schema" if form.get("pr_isolation") == "schema" else "database",
        "diff_samples": str(form.get("diff_samples", "20")).strip(),
        # Only a CI job's form has the checkbox; any other job keeps the default.
        "diff_skip_time_columns": form.get("diff_skip_time_columns") == "on"
        or form.get("on_pull_request") != "on",
    }
    errs: dict[str, Any] = {}
    if values["environment_id"] is None:
        errs["environment_id"] = "Choose an environment."
    if not 1 <= len(values["name"]) <= 80:
        errs["name"] = "Between 1 and 80 characters."
    if values["on_pull_request"] and values["on_merges_and_releases"]:
        errs["triggers"] = (
            "A job starts one way: on pull requests, or on merges and releases. Make another job for each."
        )
    samples = values["diff_samples"]
    if samples.isdigit() and int(samples) <= 100:
        values["diff_samples"] = int(samples)
    else:
        values["diff_samples"] = 20
        if values["on_pull_request"]:
            errs["diff_samples"] = "A number of rows, from 0 to 100."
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
    environments = _other_environments(ctx.conn, env["project_id"], env["id"])
    chosen = next((e for e in environments if e["id"] == (values.get("environment_id") or env["id"])), env)
    kind = kind or (
        job_types.kind_of({**job, "ref_kind": chosen["ref_kind"]}) if job else job_types.SCHEDULED
    )
    for e in environments:
        e["reads_flights"] = reads_flights(ctx.conn, e["id"])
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
        # An environment that isn't the project's to choose shows as the one the form is for.
        job_environment=chosen
        if (chosen := values.get("environment_id")) in {e["id"] for e in environments}
        else env["id"],
        step_kind=steps.kind_of,
        step_labels=steps.LABELS,
        # A new step of each kind. What a pull request runs is always what it changes.
        new_steps=(
            {k: v for k, v in steps.LINES.items() if k != steps.DEPLOY_FLIGHTS}
            | {steps.RUN_FLIGHTS: "run flights --changed"}
            if kind == job_types.CI
            # Checking what deploying would change is a pull request's.
            else {k: v for k, v in steps.LINES.items() if k != steps.CHECK_FLIGHTS}
        ),
        run_flights_view=steps.run_flights_view,
        flight_names=_flight_names(ctx.conn, env["project_id"]),
        status_code=status,
        **_picker(),
    )


def _flight_names(conn: Conn, project_id: int) -> dict[int, list[str]]:
    """Each environment's flights, for a Run Flights step to choose from."""
    names: dict[int, list[str]] = {}
    for f in conn.execute(
        "select f.environment_id, f.name from flights f join environments e on e.id = f.environment_id"
        " where e.project_id = %s and f.missing_since is null order by lower(f.name)",
        (project_id,),
    ):
        names.setdefault(f["environment_id"], []).append(f["name"])
    return names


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
        "select j.id, j.name, j.enabled, j.schedules_paused, j.alert_state, j.on_pull_request, j.on_merges_and_releases, j.landed_only, e.ref_kind::text as ref_kind, e.slug, p.slug as project_slug, e.name as environment_name,"
        " (select min(s.next_run_at) from job_schedules s where s.job_id = j.id and s.enabled"
        "  and not j.schedules_paused) as next_run_at,"
        " (select count(*) from job_schedules s where s.job_id = j.id and s.enabled) as schedule_count,"
        " last.id as last_id, last.number as last_number, last.status as last_status, last.finished_at as last_finished"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " left join lateral (select id, number, status::text as status, finished_at from runs r where r.job_id = j.id"
        "   order by r.id desc limit 1) last on true"
        " where (%(env)s::text is null or e.slug = %(env)s) and e.project_id = %(project)s"
        # An inactive environment's jobs only when it's asked for by name, as its page links.
        " and (e.active or e.slug = %(env)s)"
        " order by e.production desc, e.name, j.name",
        {"env": environment, "project": ctx.project_id},
    ).fetchall()
    environments = ctx.conn.execute(
        "select slug, name, production from environments where project_id = %s and active"
        " order by production desc, name",
        (ctx.project_id,),
    ).fetchall()
    return ctx.render("jobs/list.html", jobs=rows, environments=environments, environment=environment)


@router.get("/jobs/new")
def new_job_anywhere(ctx: Admin, environment: str | None = None) -> Response:
    """The Deploy page's New job button: the form, starting on the filtered environment, else production, else the
    first one."""
    row = ctx.conn.execute(
        "select slug from environments where project_id = %s and active"
        " order by (slug = %s) desc, production desc, name limit 1",
        (ctx.project_id, environment),
    ).fetchone()
    if row is None or ctx.project is None:
        return RedirectResponse(ctx.environments_path(), status_code=303)
    return RedirectResponse(f"{ctx.env_path(ctx.project['slug'], row['slug'])}/jobs/new", status_code=303)


@scoped.get("/{slug}/jobs/new")
def new_job(project: str, slug: str, ctx: Admin, type: str | None = None) -> Response:
    env = _environment(ctx.conn, project, slug)
    kind = job_types.fitting(job_types.normalize(type), env)
    values = job_types.starting_values(kind, env)
    return _job_form(ctx, env, None, values, {}, kind=kind, choose=True)


@scoped.post("/{slug}/jobs")
async def create_job(project: str, slug: str, ctx: Admin) -> Response:
    env = _environment(ctx.conn, project, slug)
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
                    ctx.conn, kept(values), schedule, ctx.user["id"], environment_slug=slug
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
    check_job(ctx.conn, env["project_id"], values, errs, job)
    check_schedules_allowed(ctx.conn, job["id"], values, errs)
    if not errs:
        assert ctx.user is not None
        try:
            with ctx.conn.transaction():
                operations.update_job(ctx.conn, kept(job), kept(values), ctx.user["id"])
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
    assert ctx.user is not None
    operations.delete_job(ctx.conn, job, ctx.user["id"])
    return RedirectResponse(f"{ctx.env_path(job['project_slug'], job['slug'])}#jobs", status_code=303)


@router.post("/jobs/{job_id}/run")
def run_job(job_id: int, ctx: Operator) -> Response:
    _job(ctx.conn, job_id)
    assert ctx.user is not None
    try:
        run_id = operations.start_job(ctx.conn, job_id, ctx.user["id"])
    except operations.CantStart as e:
        return PlainTextResponse(str(e), status_code=409)
    return _page(ctx.conn, run_id)


@router.get("/runs/command/names")
def command_names(environment: int, ctx: Operator) -> JSONResponse:
    """What a dbt command in an environment can select by, for the palette to complete."""
    if environment not in {e["id"] for e in ctx.command_environments}:
        raise NotFound()
    return JSONResponse(selection.for_environment(ctx.conn, ctx.settings.artifacts_dir, environment))


@router.post("/runs/command")
async def run_command(ctx: Operator) -> Response:
    """Queue one command from the palette, dbt's or flights', in an environment of the project showing, without a job, and
    go to the run. With something wrong, say what."""
    form = await ctx.request.form()
    environment = str(form.get("environment", ""))
    if environment not in {str(e["id"]) for e in ctx.command_environments}:
        return PlainTextResponse("Choose an environment of this project.", status_code=422)
    assert ctx.user is not None
    try:
        run_id = operations.run_command(
            ctx.conn, int(environment), str(form.get("command", "")).strip(), ctx.user["id"]
        )
    except operations.CantRunCommand as e:
        return PlainTextResponse(str(e), status_code=422)
    if ctx.request.headers.get("hx-request"):
        return HTMLResponse("", headers={"HX-Redirect": runs.numbered(ctx.conn, run_id)["path"]})
    return _page(ctx.conn, run_id)


# Runs

RUN_COLUMNS = (
    "r.id, r.number, r.status::text as status, r.trigger, r.git_ref, r.git_sha,"
    f" {steps.FIRST_SQL} as first_step,"
    " (select count(*) from run_steps s where s.run_id = r.id) as step_count,"
    " r.queued_at, r.started_at, r.finished_at, r.exit_code, r.error, r.cancel_requested, r.defer_run_id,"
    " (select d.number from runs d where d.id = r.defer_run_id) as defer_run_number,"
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
# request's, its job, environment, steps and kind, the commit it built or its ref, and who started it.
RUN_MATCHES = (
    "(ltrim(w, '#') in (r.number::text, r.pr_number::text)"
    " or j.name ilike '%%' || w || '%%' or e.name ilike '%%' || w || '%%'"
    f" or exists (select 1 from run_steps s where s.run_id = r.id and {steps.LINE_SQL} ilike '%%' || w || '%%')"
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
        " and (e.active or e.slug = %(env)s)"
        " and (%(before)s::bigint is null or r.number < %(before)s)"
        " and (%(status)s = '' or r.status::text = %(status)s)"
        # A run without a pull request, a commit or a starter has nulls there, which must count as no match.
        f" and not exists (select 1 from unnest(%(words)s::text[]) w where not coalesce({RUN_MATCHES}, false))"
        " order by r.id desc limit 50",
        {"env": environment, "before": before, "project": ctx.project_id, "status": status, "words": words},
    ).fetchall()
    older = rows[-1]["number"] if len(rows) == 50 else None
    # Every environment that runs: a local one never does.
    environments = ctx.conn.execute(
        "select slug, name, production from environments where project_id = %s and active"
        " order by production desc, name",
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


def _run_id(conn: Conn, project: str, number: int) -> int:
    """A run's id, from its project and its number there."""
    row = conn.execute(
        "select r.id from runs r join projects p on p.id = r.project_id where p.slug = %s and r.number = %s",
        (project, number),
    ).fetchone()
    if row is None:
        raise NotFound()
    return row["id"]


def _page(conn: Conn, run_id: int) -> RedirectResponse:
    """Go to a run's page."""
    return RedirectResponse(runs.numbered(conn, run_id)["path"], status_code=303)


def _run(conn: Conn, run_id: int) -> dict[str, Any]:
    run = conn.execute(f"select {RUN_COLUMNS} {RUN_FROM} where r.id = %s", (run_id,)).fetchone()
    if run is None:
        raise NotFound()
    return run


def _dive_shares(ctx: Ctx, run: dict[str, Any]) -> dict[str, Any]:
    """For a run that publishes or checks dives, the databases its dives read as databases, and sharing them."""
    row = ctx.conn.execute(
        "select r.dives_report, e.*, p.slug as project_slug, p.dives_dir from runs r join environments e on e.id = r.environment_id"
        " join projects p on p.id = e.project_id where r.id = %s",
        (run["id"],),
    ).fetchone()
    unshared = ((row or {}).get("dives_report") or {}).get("unshared") or []
    if not unshared:
        return {}
    return {
        "dive_shares": routes_dives.share_states(ctx.conn, run["project_id"], unshared),
        "share_env": row,
        "dives_dir": row["dives_dir"],
        "here": runs.path(run["project_slug"], run["number"]),
    }


def _diff_save(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """Whether the run's diff can be saved to MotherDuck, and the latest save's run and where it went."""
    row = conn.execute(
        "select d.save_run_id, r.number as save_run_number, d.saved_to, d.saved_tables, r.status::text as status"
        " from data_diffs d"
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
        # A flight deleted since has no page, only its runs.
        flight["url"] = (
            f"{ctx.env_path(flight['project_slug'], flight['environment_slug'])}"
            f"/flights/{quote(flight['now'], safe='')}"
            if flight["now"]
            else None
        )
    return landed


def _steps(conn: Conn, run_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select position, kind, args, status::text as status, exit_code, started_at, finished_at, node_total,"
        " from_run_id, (select number from runs where id = from_run_id) as from_run_number from run_steps where run_id = %s order by position",
        (run_id,),
    ).fetchall()


def _command(step: dict[str, Any]) -> str:
    """A run's step as a line."""
    return steps.run_line(step["kind"], step["args"])


def _step_names(run_steps: list[dict[str, Any]]) -> dict[int, str]:
    """The timeline's step labels, shortened as the Steps panel shows them: a selection of many sources is "…"."""
    return {
        s["position"]: f"dbt {' '.join(short)}"
        if (short := landings.shortened(s["args"]))
        else steps.shown(_command(s))
        for s in run_steps
    }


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
        "buckets": results.group(nodes, {s["position"]: _command(s) for s in run_steps}),
        "result_total": len(nodes),
        "timeline": timeline.build(conn, run_id, _step_names(run_steps)),
    }


def _flight_runs(ctx: Ctx, run: dict[str, Any]) -> list[dict[str, Any]]:
    """The flights a run's steps waited for, or a pull request's flights it ran or found already run, with what its page says
    about each."""
    conn = ctx.conn
    run_id = run["id"]
    project_slug = run["project_slug"]
    page = runs.path(project_slug, run["number"])
    waited_for = conn.execute(
        "select x.id, x.status, x.error, x.flight_name as name from flight_runs x"
        " join run_flight_runs w on w.flight_run_id = x.id where w.run_id = %s order by x.id",
        (run_id,),
    ).fetchall()
    if waited_for:
        return [
            {
                "name": r["name"],
                "run": {"id": r["id"], "status": r["status"]},
                "notes": [r["error"]] if r["error"] else [],
                "url": f"/runs/flights/{r['id']}",
            }
            for r in waited_for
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
                "url": f"{page}/flights/{r['id']}",
            }
            for r in started
        ]
    return [
        {
            "name": f["name"],
            "run": f["run"],
            "notes": flight_checks.notes(f["run"]) or ([f["run"]["error"]] if f["run"].get("error") else []),
            "url": f"/{project_slug}/runs/{f['run']['check_run_number']}/flights/{f['run']['id']}"
            if "id" in f["run"]
            else None,
        }
        for f in report["flights"]
        if f.get("run")
    ]


@numbered.get("/flights/{flight_run_id}")
def show_pr_flight_run(project: str, number: int, flight_run_id: int, ctx: Operator) -> Response:
    """A pull request's run of a flight, from the run that ran it."""
    run_id = _run_id(ctx.conn, project, number)
    row = ctx.conn.execute(
        "select x.*, exists (select 1 from pull_request_flights p where p.flight_id = x.flight_id) as deployed"
        " from pull_request_flight_runs x where x.id = %s and x.run_id = %s",
        (flight_run_id, run_id),
    ).fetchone()
    if row is None:
        raise NotFound()
    run = _run(ctx.conn, run_id)
    f = next((f for f in _flight_runs(ctx, run) if f["run"].get("id") == flight_run_id), None)
    return ctx.render(
        "runs/flight.html",
        run={**run, "log": row["log"], "log_truncated": row["log_truncated"]},
        debug_prompt=prompts.for_flight_run(ctx.conn, flight_run_id, ctx.settings.base_url),
        flight_run=row,
        status=flight_checks.shown_status(row),
        f=f,
        beside=flight_checks.beside(f["run"] if f else {}),
        # Closing the pull request deletes its flights, and their pages with them.
        motherduck_url=flights.app_url(row["flight_id"], row["run_number"]) if row["deployed"] else None,
        finished=row["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
        workflow=flight_charts.for_run(ctx.conn, "pull_request_flight_runs", row, row["flight_id"]),
    )


@numbered.get("")
def show_run(project: str, number: int, ctx: Viewer) -> Response:
    run_id = _run_id(ctx.conn, project, number)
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
        debug_prompt=prompts.for_run(ctx.conn, run_id, ctx.settings.base_url),
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else 0,
        **_results(ctx.conn, run_id, run_steps),
        steps=[
            {
                **s,
                "name": steps.shown(_command(s)),
                "short": f"dbt {' '.join(short)}" if (short := landings.shortened(s["args"])) else None,
            }
            for s in run_steps
        ],
        builds=any(s["kind"] == steps.DBT and not s["from_run_id"] for s in run_steps),
        runs_flights=any(s["kind"] == steps.RUN_FLIGHTS for s in run_steps),
        waiting=runs.waiting_for(ctx.conn, run_id),
        flight_runs=_flight_runs(ctx, run),
        landed=_landed(ctx, run_id),
        # A diff holds rows of the data itself, so it's for operators and admins, not viewers.
        diff=diffs.load(ctx.conn, run_id),
        diff_save=_diff_save(ctx.conn, run_id),
        artifacts=run_artifacts.listing(ctx.settings.artifacts_dir, run_id),
        finished=run["status"] in runs.FINISHED,
        can_rerun=(rerun_reason := reruns.blocker(ctx.conn, run_id)) is None,
        # Rerun stays, turned off, when only the repository stops it.
        run_blocker=(
            blocker
            if (blocker := ctx.run_blocker(run["project_id"]))
            and rerun_reason == checks.blocker_sentence(blocker)
            else None
        ),
        blocked=_blocked(ctx.conn, run) if run["status"] == "blocked" else None,
        **_dive_shares(ctx, run),
    )


@numbered.get("/artifacts/{path:path}")
def download_artifact(project: str, number: int, path: str, ctx: Operator) -> Response:
    """One of a run's kept artifacts, as a download. Paths that lead out of the run's directory aren't found."""
    run_id = _run_id(ctx.conn, project, number)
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


@numbered.get("/results/detail")
def result_detail(project: str, number: int, step: int, node: str, ctx: Operator) -> Response:
    """One result's facts, loaded when its row is opened."""
    run_id = _run_id(ctx.conn, project, number)
    row = ctx.conn.execute(
        "select step, unique_id, resource_type, status, execution_time, message, failures, detail"
        " from run_nodes where run_id = %s and step = %s and unique_id = %s",
        (run_id, step, node),
    ).fetchone()
    if row is None:
        raise NotFound()
    run_steps = ctx.conn.execute(
        "select position, kind, args from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    here = next((s for s in run_steps if s["position"] == step), None)
    # Only worth saying when there's more than one step to tell apart, and as the command, not a number.
    step_command = _command(here) if here and len(run_steps) > 1 else None
    return ctx.render(
        "runs/_result_detail.html", n=row, step_command=step_command, **results.detail_view(row)
    )


@numbered.get("/log.txt")
def download_log(project: str, number: int, ctx: Operator) -> Response:
    """The whole log as a plain text file, in order and without color codes. Works while the run is going."""
    run_id = _run_id(ctx.conn, project, number)
    run = _run(ctx.conn, run_id)
    rows = ctx.conn.execute("select line from run_logs where run_id = %s order by seq", (run_id,)).fetchall()
    text = "".join(f"{ansi.strip(row['line'])}\n" for row in rows)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", run["job_name"] or "run").strip("-") or "dbt"
    return PlainTextResponse(
        text,
        headers={
            "Content-Disposition": f'attachment; filename="{name}-run-{number}.log"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@numbered.get("/log")
def run_log(project: str, number: int, ctx: Operator, after: int = 0, results_seen: int = 0) -> Response:
    """New log lines since `after`, for the live log, and the results panel again once more results are in
    than the page has (`results_seen`). Reloads the page once the run finishes."""
    run_id = _run_id(ctx.conn, project, number)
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
    run_steps = _steps(ctx.conn, run_id)
    panel = _results(ctx.conn, run_id, run_steps) if total != results_seen else {}
    return ctx.render(
        "runs/_log_update.html",
        run=run,
        flight_runs=_flight_runs(ctx, run),
        waiting=runs.waiting_for(ctx.conn, run_id),
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else after,
        **(panel or {"result_total": total}),
        # Every poll, since a node that starts adds no result, and a running one's bar grows.
        **({} if panel else {"timeline": timeline.build(ctx.conn, run_id, _step_names(run_steps))}),
    )


@numbered.post("/diff/save")
def save_diff(project: str, number: int, ctx: Operator) -> Response:
    """Write the run's data diff to MotherDuck, beside the pull request's build, to dig into there."""
    run_id = _run_id(ctx.conn, project, number)
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    try:
        save_run = operations.save_diff(ctx.conn, run_id, ctx.user["id"])
    except operations.CantSave as e:
        return PlainTextResponse(str(e), status_code=409)
    return _page(ctx.conn, save_run)


# A blocked run: what's missing, and the reconcile operations that fix it


def _fix_plan(conn: Conn, run_id: int, lock: bool = False) -> dict[str, Any] | None:
    """The latest reconcile plan read for a blocked run."""
    return conn.execute(
        "select p.*, p.read_at < now() - %s::interval as expired, a.display_name as applied_by_name,"
        " (select number from runs where id = p.rerun_id) as rerun_number"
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


@numbered.get("/fix")
def blocked_partial(project: str, number: int, ctx: Operator) -> Response:
    """The blocked panel alone, polled while the plan is read or applied. Once the fix is applied and the run
    started again, goes to the new run."""
    run_id = _run_id(ctx.conn, project, number)
    run = _run(ctx.conn, run_id)
    blocked = _blocked(ctx.conn, run)
    if blocked["plan"] and blocked["plan"]["rerun_id"]:
        return HTMLResponse(
            "", headers={"HX-Redirect": runs.numbered(ctx.conn, blocked["plan"]["rerun_id"])["path"]}
        )
    return ctx.render("runs/_blocked.html", run=run, blocked=blocked)


@numbered.post("/fix")
def apply_fix(project: str, number: int, ctx: Operator) -> Response:
    """Apply what fixes a blocked run, only operations that add, then run it again."""
    run_id = _run_id(ctx.conn, project, number)
    run = _run(ctx.conn, run_id)
    assert ctx.user is not None
    plan = _fix_plan(ctx.conn, run_id, lock=True)
    if run["status"] != "blocked" or plan is None or plan["status"] != "ready" or plan["expired"]:
        return _page(ctx.conn, run_id)
    env = _run_environment(ctx.conn, run)
    chosen = {o["id"] for o in reconcile.fix(plan, env)["operations"]} if env else set()
    if not chosen:
        return _page(ctx.conn, run_id)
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
    return _page(ctx.conn, run_id)


@numbered.post("/fix/check")
def check_fix(project: str, number: int, ctx: Operator) -> Response:
    """Read the project's plan again for a blocked run, when the last one is out of date or failed."""
    run_id = _run_id(ctx.conn, project, number)
    run = _run(ctx.conn, run_id)
    assert ctx.user is not None
    if run["status"] == "blocked":
        plan_id = reconcile.request(ctx.conn, run["project_id"], "check", ctx.user["id"])
        if plan_id is not None:
            ctx.conn.execute("update reconcile_plans set run_id = %s where id = %s", (run_id, plan_id))
            audit.record(ctx.conn, ctx.user["id"], "reconcile.check", "run", run_id)
    return _page(ctx.conn, run_id)


@numbered.post("/cancel")
def cancel_run(project: str, number: int, ctx: Operator) -> Response:
    run_id = _run_id(ctx.conn, project, number)
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    operations.cancel_run(ctx.conn, run_id, ctx.user["id"])
    return _page(ctx.conn, run_id)


@numbered.post("/rerun")
def rerun(project: str, number: int, ctx: Operator) -> Response:
    run_id = _run_id(ctx.conn, project, number)
    _run(ctx.conn, run_id)
    assert ctx.user is not None
    try:
        new_id = operations.rerun(ctx.conn, run_id, ctx.user["id"])
    except operations.CantRerun as e:
        return PlainTextResponse(str(e), status_code=409)
    return _page(ctx.conn, new_id)
