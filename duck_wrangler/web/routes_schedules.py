"""A job's read-only page, and the Schedule tab of its editor: schedules and blackout windows."""

from datetime import UTC, datetime, time
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duck_wrangler import audit, schedules
from duck_wrangler.schedules import DAY_SETS, ScheduleError
from duck_wrangler.web.context import Ctx, NotFound, Operator, Viewer
from duck_wrangler.web.routes_alerts import recipients_for
from duck_wrangler.web.routes_runs import _job

router = APIRouter()


def _local(moment: datetime | None, timezone: str) -> str:
    if moment is None:
        return "—"
    return moment.astimezone(schedules.zone(timezone)).strftime("%a %Y-%m-%d %H:%M %Z")


def _schedules(ctx: Ctx, job: dict[str, Any]) -> list[dict[str, Any]]:
    rows = ctx.conn.execute(
        "select * from job_schedules where job_id = %s order by id", (job["id"],)
    ).fetchall()
    return [
        {
            **s,
            "description": schedules.describe(s["cron"]),
            "next_local": _local(s["next_run_at"], s["timezone"])
            if s["enabled"] and not job["schedules_paused"]
            else "Paused",
        }
        for s in rows
    ]


def _blackouts(ctx: Ctx, job_id: int) -> list[dict[str, Any]]:
    return [
        {
            "id": b["id"],
            "label": schedules.Blackout(b["timezone"], b["days"], b["starts_at"], b["ends_at"]).label(),
        }
        for b in ctx.conn.execute(
            "select id, timezone, days::text as days, starts_at, ends_at from job_blackouts"
            " where job_id = %s order by starts_at",
            (job_id,),
        )
    ]


@router.get("/jobs/{job_id}")
def show_job(job_id: int, ctx: Viewer) -> Response:
    """The job as it is: its steps, when it runs, who hears about it, and what it did."""
    job = _job(ctx.conn, job_id)
    triggers = ctx.conn.execute(
        "select at, kind, due_at, outcome, reason, run_id from trigger_log"
        " where job_id = %s order by id desc limit 50",
        (job_id,),
    ).fetchall()
    recent = ctx.conn.execute(
        "select r.id, r.status::text as status, r.trigger, r.queued_at, r.finished_at, r.git_sha, p.repo_url"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " where r.job_id = %s order by r.id desc limit 20",
        (job_id,),
    ).fetchall()
    return ctx.render(
        "jobs/detail.html",
        job=job,
        schedules=_schedules(ctx, job),
        blackouts=_blackouts(ctx, job_id),
        triggers=triggers,
        recent_runs=recent,
        recipients=recipients_for(ctx.conn, job_id=job_id),
        inherited_recipients=recipients_for(ctx.conn, environment_id=job["environment_id"]),
    )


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
        blackouts=_blackouts(ctx, job_id),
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


@router.get("/jobs/{job_id}/edit/schedule")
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
    paused = not job["schedules_paused"]
    ctx.conn.execute("update jobs set schedules_paused = %s where id = %s", (paused, job_id))
    # Resuming starts from now, so the job doesn't run for the times it was paused.
    for s in ctx.conn.execute(
        "select id, cron, timezone from job_schedules where job_id = %s and enabled", (job_id,)
    ).fetchall():
        next_at = None if paused else schedules.next_run(s["cron"], s["timezone"], datetime.now(UTC))
        ctx.conn.execute("update job_schedules set next_run_at = %s where id = %s", (next_at, s["id"]))
    assert ctx.user is not None
    audit.record(
        ctx.conn, ctx.user["id"], "schedules.pause" if paused else "schedules.resume", "job", job_id, {}
    )
    return RedirectResponse(f"/jobs/{job_id}/edit/schedule", status_code=303)


def _days(value: str) -> str:
    if value not in DAY_SETS:
        raise ScheduleError("Choose which days.")
    return value


async def _posted_schedule(ctx: Ctx) -> tuple[dict[str, Any], tuple[str, str, datetime] | ScheduleError]:
    """The frequency picker as submitted, and the cron, time zone and next run it makes, or why it makes none."""
    data = await ctx.request.form()
    form = {k: str(v) for k, v in data.items() if k != "days"}
    days = [str(d) for d in data.getlist("days")]
    form_state = {**form, "days": days}
    try:
        cron = schedules.build_cron(form, days)
        timezone = form.get("timezone", "").strip()
        schedules.zone(timezone)
        next_at = schedules.next_run(cron, timezone, datetime.now(UTC))
        if next_at is None:
            raise ScheduleError("That schedule never runs.")
    except ScheduleError as e:
        return form_state, e
    return form_state, (cron, timezone, next_at)


@router.post("/jobs/{job_id}/schedules")
async def add_schedule(job_id: int, ctx: Operator) -> Response:
    job = _job(ctx.conn, job_id)
    form_state, result = await _posted_schedule(ctx)
    if isinstance(result, ScheduleError):
        return _schedule_tab(ctx, job_id, errors={"schedule": str(result)}, form=form_state, status=422)
    cron, timezone, next_at = result
    if job["schedules_paused"]:
        next_at = None
    row = ctx.conn.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, %s, %s) returning id",
        (job_id, cron, timezone, next_at),
    ).fetchone()
    assert row is not None and ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "schedule.create",
        "job",
        job_id,
        {"schedule": row["id"], "cron": cron, "timezone": timezone},
    )
    return RedirectResponse(f"/jobs/{job_id}/edit/schedule", status_code=303)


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
    cron, timezone, next_at = result
    # A paused schedule, or one whose job's schedules are paused, stays paused with its new times.
    if not s["enabled"] or job["schedules_paused"]:
        next_at = None
    ctx.conn.execute(
        "update job_schedules set cron = %s, timezone = %s, next_run_at = %s where id = %s",
        (cron, timezone, next_at, schedule_id),
    )
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "schedule.update",
        "job",
        job["id"],
        {
            "schedule": schedule_id,
            "from": {"cron": s["cron"], "timezone": s["timezone"]},
            "to": {"cron": cron, "timezone": timezone},
        },
    )
    return RedirectResponse(f"/jobs/{job['id']}/edit/schedule", status_code=303)


@router.post("/schedules/{schedule_id}/toggle")
def toggle_schedule(schedule_id: int, ctx: Operator) -> Response:
    s = _schedule(ctx, schedule_id)
    enabled = not s["enabled"]
    # Resuming starts from now, so a paused schedule doesn't fire for the time it was paused. While the
    # job's schedules are paused it gets a next time when they resume.
    running = enabled and not _job(ctx.conn, s["job_id"])["schedules_paused"]
    next_at = schedules.next_run(s["cron"], s["timezone"], datetime.now(UTC)) if running else None
    ctx.conn.execute(
        "update job_schedules set enabled = %s, next_run_at = %s where id = %s",
        (enabled, next_at, schedule_id),
    )
    assert ctx.user is not None
    action = "schedule.resume" if enabled else "schedule.pause"
    audit.record(ctx.conn, ctx.user["id"], action, "job", s["job_id"], {"schedule": schedule_id})
    return RedirectResponse(f"/jobs/{s['job_id']}/edit/schedule", status_code=303)


@router.post("/schedules/{schedule_id}/delete")
def delete_schedule(schedule_id: int, ctx: Operator) -> Response:
    s = _schedule(ctx, schedule_id)
    ctx.conn.execute("delete from job_schedules where id = %s", (schedule_id,))
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "schedule.delete",
        "job",
        s["job_id"],
        {"schedule": schedule_id, "cron": s["cron"]},
    )
    return RedirectResponse(f"/jobs/{s['job_id']}/edit/schedule", status_code=303)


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
    form = {"starts_at": starts_at, "ends_at": ends_at, "timezone": timezone, "days": days}
    try:
        start, end = time.fromisoformat(starts_at), time.fromisoformat(ends_at)
        if start == end:
            raise ScheduleError("The window needs different start and end times.")
        schedules.zone(timezone.strip())
        days = _days(days)
    except ValueError as e:
        message = str(e) if isinstance(e, ScheduleError) else "Times look like 22:00."
        return _schedule_tab(ctx, job_id, errors={"blackout": message}, form=form, status=422)
    ctx.conn.execute(
        "insert into job_blackouts (job_id, timezone, days, starts_at, ends_at) values (%s, %s, %s, %s, %s)",
        (job_id, timezone.strip(), days, start, end),
    )
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "blackout.create", "job", job_id, form)
    return RedirectResponse(f"/jobs/{job_id}/edit/schedule#blackouts", status_code=303)


@router.post("/blackouts/{blackout_id}/delete")
def delete_blackout(blackout_id: int, ctx: Operator) -> Response:
    row = ctx.conn.execute(
        "delete from job_blackouts where id = %s returning job_id", (blackout_id,)
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "blackout.delete", "job", row["job_id"], {"blackout": blackout_id})
    return RedirectResponse(f"/jobs/{row['job_id']}/edit/schedule#blackouts", status_code=303)
