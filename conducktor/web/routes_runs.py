"""Jobs, and the runs they start."""

import re
from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg import errors

from conducktor import audit, runs
from conducktor.db import Conn
from conducktor.web.context import Admin, Ctx, NotFound, Operator, Viewer

router = APIRouter()

COMMANDS = ("build", "run", "test", "seed", "snapshot", "parse")
# Node selection syntax: names, paths, tags, methods, graph operators. No shell metacharacters.
SELECTOR = re.compile(r"^[\w.:/*+@,\- ]{0,500}$")
JOB_FIELDS = (
    "name",
    "command",
    "select_spec",
    "exclude_spec",
    "full_refresh",
    "defer_environment_id",
    "enabled",
)


def _environment(conn: Conn, slug: str) -> dict[str, Any]:
    env = conn.execute("select * from environments where slug = %s", (slug,)).fetchone()
    if env is None:
        raise NotFound()
    return env


def _job(conn: Conn, job_id: int) -> dict[str, Any]:
    job = conn.execute(
        "select j.*, j.command::text as command, e.slug, e.name as environment_name"
        " from jobs j join environments e on e.id = j.environment_id where j.id = %s",
        (job_id,),
    ).fetchone()
    if job is None:
        raise NotFound()
    return job


def _other_environments(conn: Conn) -> list[dict[str, Any]]:
    return conn.execute("select id, name from environments order by name").fetchall()


def validate_job(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {
        "name": form.get("name", "").strip(),
        "command": form.get("command", ""),
        "select_spec": " ".join(form.get("select_spec", "").split()) or None,
        "exclude_spec": " ".join(form.get("exclude_spec", "").split()) or None,
        "full_refresh": form.get("full_refresh") == "on",
        "enabled": form.get("enabled") == "on",
        "defer_environment_id": int(form["defer_environment_id"])
        if form.get("defer_environment_id", "").isdigit()
        else None,
    }
    errs = {}
    if not 1 <= len(values["name"]) <= 80:
        errs["name"] = "Between 1 and 80 characters."
    if values["command"] not in COMMANDS:
        errs["command"] = "Choose a dbt command."
    for key in ("select_spec", "exclude_spec"):
        if values[key] and not SELECTOR.match(values[key]):
            errs[key] = "dbt selection syntax only: names, paths, tags, methods and + @ * operators."
    return values, errs


def _job_form(ctx: Ctx, env: dict[str, Any], job: dict[str, Any] | None, values, errs, status: int = 200):
    return ctx.render(
        "jobs/form.html",
        env=env,
        job=job,
        values=values,
        errors=errs,
        commands=COMMANDS,
        environments=_other_environments(ctx.conn),
        status_code=status,
    )


# Jobs


@router.get("/environments/{slug}/jobs/new")
def new_job(slug: str, ctx: Admin) -> Response:
    env = _environment(ctx.conn, slug)
    return _job_form(ctx, env, None, {"command": "build", "enabled": True}, {})


@router.post("/environments/{slug}/jobs")
async def create_job(slug: str, ctx: Admin) -> Response:
    env = _environment(ctx.conn, slug)
    values, errs = validate_job({k: str(v) for k, v in (await ctx.request.form()).items()})
    job = None
    if not errs:
        try:
            with ctx.conn.transaction():
                job = ctx.conn.execute(
                    "insert into jobs (environment_id, name, command, select_spec, exclude_spec,"
                    " full_refresh,"
                    " defer_environment_id, enabled) values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
                    (
                        env["id"],
                        values["name"],
                        values["command"],
                        values["select_spec"],
                        values["exclude_spec"],
                        values["full_refresh"],
                        values["defer_environment_id"],
                        values["enabled"],
                    ),
                ).fetchone()
        except errors.UniqueViolation:
            errs["name"] = "This environment already has a job with that name."
        except errors.ForeignKeyViolation:
            errs["defer_environment_id"] = "Choose an environment."
    if errs:
        return _job_form(ctx, env, None, values, errs, 422)
    assert job is not None and ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "job.create", "job", job["id"], {"environment": slug, **values})
    return RedirectResponse(f"/environments/{slug}#jobs", status_code=303)


@router.get("/jobs/{job_id}/edit")
def edit_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    return _job_form(ctx, _environment(ctx.conn, job["slug"]), job, job, {})


@router.post("/jobs/{job_id}")
async def update_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    env = _environment(ctx.conn, job["slug"])
    values, errs = validate_job({k: str(v) for k, v in (await ctx.request.form()).items()})
    if not errs:
        try:
            with ctx.conn.transaction():
                ctx.conn.execute(
                    "update jobs set name = %s, command = %s, select_spec = %s, exclude_spec = %s,"
                    " full_refresh = %s, defer_environment_id = %s, enabled = %s, updated_at = now()"
                    " where id = %s",
                    (*(values[k] for k in JOB_FIELDS), job_id),
                )
        except errors.UniqueViolation:
            errs["name"] = "This environment already has a job with that name."
    if errs:
        return _job_form(ctx, env, job, values, errs, 422)
    changed = {k: {"from": job[k], "to": values[k]} for k in JOB_FIELDS if job[k] != values[k]}
    if changed:
        assert ctx.user is not None
        audit.record(ctx.conn, ctx.user["id"], "job.update", "job", job_id, changed)
    return RedirectResponse(f"/environments/{job['slug']}#jobs", status_code=303)


@router.post("/jobs/{job_id}/delete")
def delete_job(job_id: int, ctx: Admin) -> Response:
    job = _job(ctx.conn, job_id)
    ctx.conn.execute("delete from jobs where id = %s", (job_id,))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "job.delete", "job", job_id, {"name": job["name"]})
    return RedirectResponse(f"/environments/{job['slug']}#jobs", status_code=303)


@router.post("/jobs/{job_id}/run")
def run_job(job_id: int, ctx: Operator) -> Response:
    _job(ctx.conn, job_id)
    assert ctx.user is not None
    run_id = runs.enqueue_job(ctx.conn, job_id, "manual", ctx.user["id"])
    audit.record(ctx.conn, ctx.user["id"], "run.start", "run", run_id, {"job": job_id})
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


# Runs

RUN_COLUMNS = (
    "r.id, r.status::text as status, r.trigger, r.command::text as command, r.args, r.git_ref, r.git_sha,"
    " r.queued_at, r.started_at, r.finished_at, r.exit_code, r.error, r.cancel_requested, r.defer_run_id,"
    " r.dbt_version, r.duckdb_version, e.slug, e.name as environment_name,"
    " j.id as job_id, j.name as job_name,"
    " u.display_name as triggered_by_name"
)
RUN_FROM = (
    " from runs r join environments e on e.id = r.environment_id"
    " left join jobs j on j.id = r.job_id left join users u on u.id = r.triggered_by"
)


@router.get("/runs")
def list_runs(ctx: Viewer, environment: str | None = None, before: int | None = None) -> Response:
    rows = ctx.conn.execute(
        f"select {RUN_COLUMNS} {RUN_FROM}"
        " where (%(env)s::text is null or e.slug = %(env)s)"
        " and (%(before)s::bigint is null or r.id < %(before)s)"
        " order by r.id desc limit 50",
        {"env": environment, "before": before},
    ).fetchall()
    older = rows[-1]["id"] if len(rows) == 50 else None
    return ctx.render("runs/list.html", runs=rows, environment=environment, older=older)


def _run(conn: Conn, run_id: int) -> dict[str, Any]:
    run = conn.execute(f"select {RUN_COLUMNS} {RUN_FROM} where r.id = %s", (run_id,)).fetchone()
    if run is None:
        raise NotFound()
    return run


@router.get("/runs/{run_id}")
def show_run(run_id: int, ctx: Viewer) -> Response:
    run = _run(ctx.conn, run_id)
    lines = ctx.conn.execute(
        "select seq, line from run_logs where run_id = %s order by seq", (run_id,)
    ).fetchall()
    nodes = ctx.conn.execute(
        "select unique_id, resource_type, status, execution_time, message, failures from run_nodes"
        " where run_id = %s order by (status in ('success', 'pass', 'skipped')), unique_id",
        (run_id,),
    ).fetchall()
    return ctx.render(
        "runs/detail.html",
        run=run,
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else 0,
        nodes=nodes,
        finished=run["status"] in runs.FINISHED,
    )


@router.get("/runs/{run_id}/log")
def run_log(run_id: int, ctx: Viewer, after: int = 0) -> Response:
    """New log lines since `after`, for the live log. Reloads the page once the run finishes."""
    run = _run(ctx.conn, run_id)
    lines = ctx.conn.execute(
        "select seq, line from run_logs where run_id = %s and seq > %s order by seq limit 2000",
        (run_id, after),
    ).fetchall()
    finished = run["status"] in runs.FINISHED
    if finished and len(lines) < 2000:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    return ctx.render(
        "runs/_log_update.html", run=run, lines=lines, last_seq=lines[-1]["seq"] if lines else after
    )


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: int, ctx: Operator) -> Response:
    _run(ctx.conn, run_id)
    status = runs.request_cancel(ctx.conn, run_id)
    if status:
        assert ctx.user is not None
        audit.record(ctx.conn, ctx.user["id"], "run.cancel", "run", run_id)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)
