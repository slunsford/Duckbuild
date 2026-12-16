"""A job's Overview and Schedule tabs: schedules and blackout windows."""

from datetime import UTC, datetime, time
from typing import Annotated, Any, LiteralString

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duckbuild import audit, job_types, operations, schedules
from duckbuild.db import Conn
from duckbuild.schedules import DAY_SETS, ScheduleError
from duckbuild.web.context import Ctx, NotFound, Operator
from duckbuild.web.routes_runs import _job

router = APIRouter()


def _schedules(ctx: Ctx, job: dict[str, Any]) -> list[dict[str, Any]]:
    rows = ctx.conn.execute(
        "select * from job_schedules where job_id = %s order by id", (job["id"],)
    ).fetchall()
    return [
        {
            **s,
            "description": schedules.describe(s["cron"]),
            # After flights land, a schedule's times are when the job has to have run by.
            "due": schedules.describe(s["cron"], "by"),
            "next_at": s["next_run_at"] if s["enabled"] and not job["schedules_paused"] else None,
        }
        for s in rows
    ]


def _next_at(rows: list[dict[str, Any]]) -> datetime | None:
    return min((s["next_at"] for s in rows if s["next_at"]), default=None)


@router.get("/jobs/{job_id}")
def show_job(job_id: int, ctx: Operator) -> Response:
    """What the job did, and when it runs next."""
    job = _job(ctx.conn, job_id)
    triggers = ctx.conn.execute(
        "select t.at, t.kind, t.due_at, t.outcome, t.reason, t.run_id, r.number as run_number from trigger_log t"
        " left join runs r on r.id = t.run_id where t.job_id = %s order by t.id desc limit 50",
        (job_id,),
    ).fetchall()
    recent = ctx.conn.execute(
        "select r.id, r.number, r.status::text as status, r.trigger, r.pr_number, r.queued_at, r.started_at, r.finished_at, r.git_sha,"
        " p.repo_url, u.display_name as triggered_by_name, e.ref_kind::text as ref_kind, e.ref_name, r.git_ref,"
        " pr.title as pr_title, pr.url as pr_url"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " left join users u on u.id = r.triggered_by"
        " left join pull_requests pr on pr.project_id = r.project_id and pr.number = r.pr_number"
        " where r.job_id = %s order by r.id desc limit 20",
        (job_id,),
    ).fetchall()
    return ctx.render(
        "jobs/detail.html",
        tab="overview",
        job=job,
        next_at=_next_at(_schedules(ctx, job)) if job["enabled"] else None,
        triggers=triggers,
        recent_runs=recent,
        pr_groups=_by_pull_request(recent) if job_types.kind_of(job) == job_types.CI else None,
    )


def _by_pull_request(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A CI job's runs under their pull requests, the one with the newest run first."""
    groups: dict[int | None, dict[str, Any]] = {}
    for r in runs:
        group = groups.setdefault(
            r["pr_number"], {"number": r["pr_number"], "title": r["pr_title"], "url": r["pr_url"], "runs": []}
        )
        group["runs"].append(r)
    return list(groups.values())


def _schedule_tab(
    ctx: Ctx,
    job_id: int,
    *,
    editing: int | None = None,
    errors: dict[str, str] | None = None,
    form=None,
    status: int = 200,
):
    job = _job(ctx.conn, job_id)
    return ctx.render(
        "jobs/schedule.html",
        job=job,
        tab="schedule",
        editing=editing,
        schedules=_schedules(ctx, job),
        blackouts=blackouts_for(ctx.conn, "job_blackouts", "job_id", job_id),
        day_sets=DAY_SETS,
        weekdays=schedules.WEEKDAYS,
        frequencies=schedules.FREQUENCIES,
        hour_steps=schedules.HOUR_STEPS,
        minute_steps=schedules.MINUTE_STEPS,
        timezones=schedules.timezones(),
        errors=errors or {},
        form=form or {},
        status_code=status,
    )


@router.get("/jobs/{job_id}/settings/schedule")
def edit_schedule(job_id: int, ctx: Operator, edit: int | None = None) -> Response:
    """The Schedule tab. With edit, its form holds that schedule's choices, to change it in place."""
    if edit is None:
        return _schedule_tab(ctx, job_id)
    s = _schedule(ctx, edit)
    if s["job_id"] != job_id:
        raise NotFound()
    return _schedule_tab(ctx, job_id, editing=edit, form=schedules.form_for(s["cron"], s["timezone"]))


@router.post("/jobs/{job_id}/schedules/toggle")
def toggle_job_schedules(job_id: int, ctx: Operator) -> Response:
    """Pause or resume all of a job's schedules at once, keeping each one and whether it's paused on its own."""
    job = _job(ctx.conn, job_id)
    assert ctx.user is not None
    operations.set_schedules_paused(ctx.conn, job, not job["schedules_paused"], ctx.user["id"])
    return RedirectResponse(f"/jobs/{job_id}/settings/schedule", status_code=303)


def _days(value: str) -> str:
    if value not in DAY_SETS:
        raise ScheduleError("Choose which days.")
    return value


async def _posted_schedule(
    ctx: Ctx, timezone: str | None = None
) -> tuple[dict[str, Any], tuple[str, str, datetime] | ScheduleError]:
    """The frequency picker as submitted, and the cron, time zone (the one given, or its own) and next run it makes, or
    why it makes none."""
    data = await ctx.request.form()
    form = {k: str(v) for k, v in data.items() if k != "days"}
    days = [str(d) for d in data.getlist("days")]
    form_state = {**form, "days": days}
    try:
        cron = schedules.build_cron(form, days)
        timezone = timezone or form.get("timezone", "").strip()
        schedules.zone(timezone)
        next_at = schedules.next_run(cron, timezone, datetime.now(UTC))
        if next_at is None:
            raise ScheduleError("That schedule never runs.")
    except ScheduleError as e:
        return form_state, e
    return form_state, (cron, timezone, next_at)


@router.post("/jobs/{job_id}/schedules")
async def add_schedule(job_id: int, ctx: Operator) -> Response:
    _job(ctx.conn, job_id)
    form_state, result = await _posted_schedule(ctx)
    if isinstance(result, ScheduleError):
        return _schedule_tab(ctx, job_id, errors={"schedule": str(result)}, form=form_state, status=422)
    cron, timezone, _ = result
    assert ctx.user is not None
    try:
        operations.add_schedule(ctx.conn, job_id, cron, timezone, ctx.user["id"])
    except ScheduleError as e:
        return _schedule_tab(ctx, job_id, errors={"schedule": str(e)}, form=form_state, status=422)
    return RedirectResponse(f"/jobs/{job_id}/settings/schedule", status_code=303)


def _schedule(ctx: Ctx, schedule_id: int) -> dict[str, Any]:
    s = ctx.conn.execute("select * from job_schedules where id = %s", (schedule_id,)).fetchone()
    if s is None:
        raise NotFound()
    return s


@router.post("/schedules/{schedule_id}")
async def update_schedule(schedule_id: int, ctx: Operator) -> Response:
    s = _schedule(ctx, schedule_id)
    job = _job(ctx.conn, s["job_id"])
    form_state, result = await _posted_schedule(ctx)
    if isinstance(result, ScheduleError):
        return _schedule_tab(
            ctx, job["id"], editing=schedule_id, errors={"schedule": str(result)}, form=form_state, status=422
        )
    cron, timezone, _ = result
    assert ctx.user is not None
    # A paused schedule, or one whose job's schedules are paused, stays paused with its new times.
    operations.update_schedule(ctx.conn, s, job, cron, timezone, ctx.user["id"])
    return RedirectResponse(f"/jobs/{job['id']}/settings/schedule", status_code=303)


@router.post("/schedules/{schedule_id}/toggle")
def toggle_schedule(schedule_id: int, ctx: Operator) -> Response:
    s = _schedule(ctx, schedule_id)
    assert ctx.user is not None
    operations.set_schedule_paused(ctx.conn, s, _job(ctx.conn, s["job_id"]), s["enabled"], ctx.user["id"])
    return RedirectResponse(f"/jobs/{s['job_id']}/settings/schedule", status_code=303)


@router.post("/schedules/{schedule_id}/delete")
def delete_schedule(schedule_id: int, ctx: Operator) -> Response:
    s = _schedule(ctx, schedule_id)
    assert ctx.user is not None
    operations.delete_schedule(ctx.conn, s, ctx.user["id"])
    return RedirectResponse(f"/jobs/{s['job_id']}/settings/schedule", status_code=303)


def blackouts_for(
    conn: Conn, table: LiteralString, column: LiteralString, owner_id: int
) -> list[dict[str, Any]]:
    """A job's or a flight's blackout windows, each with its id and its label in words."""
    return [
        {
            "id": b["id"],
            "label": schedules.Blackout(b["timezone"], b["days"], b["starts_at"], b["ends_at"]).label(),
        }
        for b in conn.execute(
            f"select id, timezone, days::text as days, starts_at, ends_at from {table}"
            f" where {column} = %s order by starts_at",
            (owner_id,),
        )
    ]


def posted_blackout(
    starts_at: str, ends_at: str, timezone: str, days: str
) -> tuple[dict[str, str], tuple[time, time, str, str] | str]:
    """The blackout form as submitted, and the window it makes, or why it makes none."""
    form = {"starts_at": starts_at, "ends_at": ends_at, "timezone": timezone, "days": days}
    try:
        start, end = time.fromisoformat(starts_at), time.fromisoformat(ends_at)
        if start == end:
            raise ScheduleError("The window needs different start and end times.")
        schedules.zone(timezone.strip())
        days = _days(days)
    except ValueError as e:
        return form, str(e) if isinstance(e, ScheduleError) else "Times look like 22:00."
    return form, (start, end, timezone.strip(), days)


@router.post("/jobs/{job_id}/blackouts")
def add_blackout(
    job_id: int,
    ctx: Operator,
    starts_at: Annotated[str, Form()],
    ends_at: Annotated[str, Form()],
    timezone: Annotated[str, Form()],
    days: Annotated[str, Form()],
) -> Response:
    _job(ctx.conn, job_id)
    form, window = posted_blackout(starts_at, ends_at, timezone, days)
    if isinstance(window, str):
        return _schedule_tab(ctx, job_id, errors={"blackout": window}, form=form, status=422)
    start, end, timezone, days = window
    ctx.conn.execute(
        "insert into job_blackouts (job_id, timezone, days, starts_at, ends_at) values (%s, %s, %s, %s, %s)",
        (job_id, timezone, days, start, end),
    )
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "blackout.create", "job", job_id, form)
    return RedirectResponse(f"/jobs/{job_id}/settings/schedule#blackouts", status_code=303)


@router.post("/blackouts/{blackout_id}/delete")
def delete_blackout(blackout_id: int, ctx: Operator) -> Response:
    row = ctx.conn.execute(
        "delete from job_blackouts where id = %s returning job_id", (blackout_id,)
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "blackout.delete", "job", row["job_id"], {"blackout": blackout_id})
    return RedirectResponse(f"/jobs/{row['job_id']}/settings/schedule#blackouts", status_code=303)
