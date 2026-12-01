"""Settings → Updates: the version running, what the updater found, and how it installs updates."""

from typing import Annotated

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duckbuild import audit, schedules, updates
from duckbuild.web.context import Admin, Ctx

router = APIRouter(prefix="/admin/updates")


def _page(
    ctx: Ctx, *, form: dict[str, str] | None = None, errors: dict[str, str] | None = None, status: int = 200
):
    instance = ctx.conn.execute("select * from instance").fetchone()
    assert instance is not None
    update = updates.active(ctx.conn)
    return ctx.render(
        "admin/updates.html",
        status_code=status,
        updates_instance=instance,
        running=updates.describe(ctx.settings.version, ctx.settings.revision)
        if ctx.settings.version
        else None,
        updater_running=updates.updater_running(instance),
        available=updates.available(instance),
        active=update,
        waiting_on=updates.running_runs(ctx.conn) if update and update["status"] == "waiting" else 0,
        history=updates.history(ctx.conn),
        modes=updates.MODES,
        tracks=updates.TRACKS,
        timezones=schedules.timezones(),
        form=form
        or {
            "track": updates.track(instance),
            "mode": instance["update_mode"],
            "window_start": updates.format_time(instance["update_window_start"]),
            "window_end": updates.format_time(instance["update_window_end"]),
            "timezone": instance["update_timezone"],
        },
        errors=errors or {},
    )


@router.get("")
def updates_page(ctx: Admin) -> Response:
    return _page(ctx)


@router.post("")
def save_settings(
    ctx: Admin,
    track: Annotated[str, Form()] = "",
    mode: Annotated[str, Form()] = "",
    window_start: Annotated[str, Form()] = "",
    window_end: Annotated[str, Form()] = "",
    timezone: Annotated[str, Form()] = "UTC",
) -> Response:
    form = {
        "track": track,
        "mode": mode,
        "window_start": window_start,
        "window_end": window_end,
        "timezone": timezone,
    }
    instance = ctx.conn.execute("select * from instance").fetchone()
    assert instance is not None and ctx.user is not None
    errors = updates.save_settings(ctx.conn, instance, form)
    if errors:
        return _page(ctx, form=form, errors=errors, status=422)
    audit.record(ctx.conn, ctx.user["id"], "instance.updates", "instance", None, form)
    return RedirectResponse("/admin/updates", status_code=303)


@router.post("/check")
def check_now(ctx: Admin) -> Response:
    updates.request_check(ctx.conn)
    return RedirectResponse("/admin/updates", status_code=303)


@router.post("/install")
def install_now(ctx: Admin) -> Response:
    assert ctx.user is not None
    updates.request_install(ctx.conn, ctx.user["id"])
    audit.record(ctx.conn, ctx.user["id"], "instance.update.install", "instance")
    return RedirectResponse("/admin/updates", status_code=303)


@router.post("/cancel")
def cancel(ctx: Admin) -> Response:
    assert ctx.user is not None
    if updates.cancel(ctx.conn):
        audit.record(ctx.conn, ctx.user["id"], "instance.update.cancel", "instance")
    return RedirectResponse("/admin/updates", status_code=303)
