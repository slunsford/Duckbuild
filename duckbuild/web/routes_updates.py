"""Settings → Updates: the version running, what the updater found, and how it installs updates."""

from typing import Annotated

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from duckbuild import audit, dbt_versions, schedules, updates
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
        dbt_channels=dbt_versions.CHANNELS,
        dbt_channel_hints=dbt_versions.CHANNEL_HINTS,
        dbt_modes=dbt_versions.MODES,
        dbt_available=dbt_versions.available(instance),
        dbt_installs={r["version"]: r for r in dbt_versions.installs(ctx.conn)},
        dbt_pinned=dbt_versions.pinned(ctx.conn),
        timezones=schedules.timezones(),
        form=form
        or {
            "track": updates.track(instance),
            "dbt_channel": instance["dbt_channel"],
            "dbt_mode": instance["dbt_mode"],
            "mode": instance["update_mode"],
            "window_start": updates.format_time(instance["update_window_start"]),
            "window_end": updates.format_time(instance["update_window_end"]),
            "timezone": instance["update_timezone"],
        },
        errors=errors or {},
    )


@router.get("")
def updates_page(ctx: Admin, installing: int | None = None) -> Response:
    """The page, and what its sections poll. A poll following an update reloads the page once that's installed."""
    if installing is not None and "hx-request" in ctx.request.headers:
        update = ctx.conn.execute("select status from updates where id = %s", (installing,)).fetchone()
        if update and update["status"] == "done":
            return HTMLResponse("", headers={"HX-Refresh": "true"})
    return _page(ctx)


@router.post("")
def save_settings(
    ctx: Admin,
    track: Annotated[str, Form()] = "",
    mode: Annotated[str, Form()] = "",
    dbt_channel: Annotated[str, Form()] = "",
    dbt_mode: Annotated[str, Form()] = "",
    window_start: Annotated[str, Form()] = "",
    window_end: Annotated[str, Form()] = "",
    timezone: Annotated[str, Form()] = "UTC",
) -> Response:
    form = {
        "track": track,
        "mode": mode,
        "dbt_channel": dbt_channel,
        "dbt_mode": dbt_mode,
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


@router.post("/check-all")
def check_all(ctx: Admin) -> Response:
    """Check for Duckbuild and dbt updates at once: the command palette's Check for Updates."""
    updates.request_check(ctx.conn)
    ctx.conn.execute("update instance set dbt_check_requested_at = now()")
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


@router.post("/dbt/check")
def check_dbt(ctx: Admin) -> Response:
    ctx.conn.execute("update instance set dbt_check_requested_at = now()")
    return RedirectResponse("/admin/updates#dbt", status_code=303)


@router.post("/dbt/install")
def install_dbt(ctx: Admin) -> Response:
    assert ctx.user is not None
    ctx.conn.execute("update instance set dbt_install_requested_at = now()")
    audit.record(ctx.conn, ctx.user["id"], "instance.dbt.install", "instance")
    return RedirectResponse("/admin/updates#dbt", status_code=303)
