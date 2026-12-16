"""Webhooks: an environment's, set up once, and which of them each of its jobs calls when a run finishes.

Operators manage them from a job's Webhooks tab, since only admins can open an environment's own pages;
admins also manage them on the environment's own Webhooks tab.
"""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response
from psycopg import errors

from duckbuild import audit, job_webhooks, sealing
from duckbuild.db import Conn
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.routes_runs import _environment, _job

router = APIRouter()
scoped = APIRouter(prefix="/{project}")  # Included after the other routers; see routes_environments.

# A job's Webhooks tab, or an environment's.
BACK = re.compile(r"^/(jobs/\d+/settings/webhooks|([a-z][a-z0-9_-]*/){1,2}settings/webhooks)$")


def webhooks_for(conn: Conn, environment_id: int, job_id: int | None = None) -> list[dict[str, Any]]:
    """An environment's webhooks, each with the jobs that call it, whether `job_id` does, and its latest call."""
    return conn.execute(
        "select h.id, h.name, h.host, h.hint, h.fires_on::text as fires_on, h.created_at,"
        " coalesce((select array_agg(j.name order by lower(j.name)) from job_webhooks l join jobs j on j.id = l.job_id"
        "   where l.webhook_id = h.id), '{}') as job_names,"
        " exists (select 1 from job_webhooks l where l.webhook_id = h.id and l.job_id = %s) as used,"
        " c.status::text as last_status, (select number from runs where id = c.run_id) as last_run_number"
        " from webhooks h left join lateral (select status, run_id from webhook_calls"
        "   where webhook_id = h.id order by id desc limit 1) c on true"
        " where h.environment_id = %s order by lower(h.name), h.id",
        (job_id, environment_id),
    ).fetchall()


def job_webhook_names(conn: Conn, job_id: int) -> list[dict[str, Any]]:
    """The webhooks a job calls, with when."""
    return conn.execute(
        "select h.name, h.host, h.fires_on::text as fires_on from job_webhooks l join webhooks h on h.id = l.webhook_id"
        " where l.job_id = %s order by lower(h.name)",
        (job_id,),
    ).fetchall()


def recent_calls(conn: Conn, *, environment_id: int | None = None, job_id: int | None = None):
    return conn.execute(
        "select c.id, c.run_id, r.number as run_number, p.slug as project_slug, c.status::text as status, c.attempts, c.response_status, c.last_error,"
        " c.sent_at, c.next_attempt_at, c.created_at, h.name, j.name as job_name"
        " from webhook_calls c join webhooks h on h.id = c.webhook_id join runs r on r.id = c.run_id"
        " join projects p on p.id = r.project_id left join jobs j on j.id = r.job_id"
        " where h.environment_id = %s or r.job_id = %s order by c.id desc limit 20",
        (environment_id, job_id),
    ).fetchall()


def panel_context(conn: Conn, environment_id: int, *, job_id: int | None = None) -> dict[str, Any]:
    return {
        "webhooks": webhooks_for(conn, environment_id, job_id),
        "calls": recent_calls(conn, job_id=job_id)
        if job_id
        else recent_calls(conn, environment_id=environment_id),
        "when": job_webhooks.WHEN,
    }


def _job_tab(ctx: Ctx, job_id: int, *, errors=None, form=None, status: int = 200) -> Response:
    job = _job(ctx.conn, job_id)
    return ctx.render(
        "jobs/webhooks.html",
        job=job,
        tab="webhooks",
        add_url=f"/jobs/{job_id}/webhooks",
        webhooks_back=f"/jobs/{job_id}/settings/webhooks",
        errors=errors or {},
        form=form or {},
        status_code=status,
        **panel_context(ctx.conn, job["environment_id"], job_id=job_id),
    )


def _check(ctx: Ctx, environment_id: int, name: str, url: str, fires_on: str):
    """The form's values, or the errors that stop it. The URL is never sent back: it may be the hook's key."""
    form = {"name": name.strip(), "fires_on": fires_on}
    errors: dict[str, str] = {}
    if not form["name"]:
        errors["name"] = "Name it, such as Deploy reports."
    elif len(form["name"]) > 100:
        errors["name"] = "Keep the name under 100 characters."
    elif ctx.conn.execute(
        "select 1 from webhooks where environment_id = %s and lower(name) = lower(%s)",
        (environment_id, form["name"]),
    ).fetchone():
        errors["name"] = "This environment already has a webhook with that name."
    if fires_on not in job_webhooks.WHEN:
        errors["fires_on"] = "Choose when it's called."
    checked = ""
    try:
        checked = job_webhooks.check_url(url)
    except job_webhooks.WebhookError as e:
        errors["url"] = str(e)
    if not errors and not ctx.settings.secrets_public_key:
        errors["url"] = (
            "DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service, so the URL can't be sealed."
        )
    return form, checked, errors


def _create(ctx: Ctx, environment_id: int, form: dict[str, str], url: str) -> int | None:
    """Add the webhook, or None if another with its name got there first."""
    assert ctx.user is not None and ctx.settings.secrets_public_key
    host = job_webhooks.host(url)
    try:
        with ctx.conn.transaction():
            row = ctx.conn.execute(
                "insert into webhooks (environment_id, name, url_sealed, host, hint, fires_on, created_by)"
                " values (%s, %s, %s, %s, %s, %s, %s) returning id",
                (
                    environment_id,
                    form["name"],
                    sealing.seal(ctx.settings.secrets_public_key, url),
                    host,
                    sealing.hint(url),
                    form["fires_on"],
                    ctx.user["id"],
                ),
            ).fetchone()
    except errors.UniqueViolation:
        return None
    assert row is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "webhook.add",
        "environment",
        environment_id,
        {"name": form["name"], "host": host, "when": form["fires_on"]},
    )
    return row["id"]


@router.get("/jobs/{job_id}/settings/webhooks")
def edit_job_webhooks(job_id: int, ctx: Operator) -> Response:
    return _job_tab(ctx, job_id)


@router.post("/jobs/{job_id}/webhooks")
def add_job_webhook(
    job_id: int,
    ctx: Operator,
    name: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    fires_on: Annotated[str, Form()] = "success",
) -> Response:
    """Add a webhook to the job's environment, called by this job."""
    job = _job(ctx.conn, job_id)
    form, checked, errs = _check(ctx, job["environment_id"], name, url, fires_on)
    webhook_id = None if errs else _create(ctx, job["environment_id"], form, checked)
    if webhook_id is None:
        errs = errs or {"name": "This environment already has a webhook with that name."}
        return _job_tab(ctx, job_id, errors=errs, form=form, status=422)
    _use(ctx, job, webhook_id, True)
    return RedirectResponse(f"/jobs/{job_id}/settings/webhooks", status_code=303)


@router.post("/jobs/{job_id}/webhooks/{webhook_id}")
def set_job_webhook(
    job_id: int, webhook_id: int, ctx: Operator, use: Annotated[str, Form()] = ""
) -> Response:
    """Choose whether the job calls one of its environment's webhooks."""
    job = _job(ctx.conn, job_id)
    _use(ctx, job, webhook_id, use == "on")
    return RedirectResponse(f"/jobs/{job_id}/settings/webhooks", status_code=303)


def _use(ctx: Ctx, job: dict[str, Any], webhook_id: int, use: bool) -> None:
    hook = ctx.conn.execute(
        "select name from webhooks where id = %s and environment_id = %s", (webhook_id, job["environment_id"])
    ).fetchone()
    if hook is None:
        raise NotFound()
    if use:
        changed = ctx.conn.execute(
            "insert into job_webhooks (job_id, webhook_id) values (%s, %s) on conflict do nothing returning job_id",
            (job["id"], webhook_id),
        ).fetchone()
    else:
        changed = ctx.conn.execute(
            "delete from job_webhooks where job_id = %s and webhook_id = %s returning job_id",
            (job["id"], webhook_id),
        ).fetchone()
    if changed:
        assert ctx.user is not None
        action = "job_webhook.use" if use else "job_webhook.stop"
        audit.record(ctx.conn, ctx.user["id"], action, "job", job["id"], {"name": hook["name"]})


@scoped.get("/{slug}/settings/webhooks")
def edit_environment_webhooks(project: str, slug: str, ctx: Admin) -> Response:
    return _environment_tab(ctx, project, slug)


def _environment_tab(
    ctx: Ctx, project: str, slug: str, *, errors=None, form=None, status: int = 200
) -> Response:
    env = _environment(ctx.conn, project, slug)
    path = ctx.env_path(project, slug)
    return ctx.render(
        "environments/webhooks.html",
        env=env,
        tab="webhooks",
        add_url=f"{path}/webhooks",
        webhooks_back=f"{path}/settings/webhooks",
        errors=errors or {},
        form=form or {},
        status_code=status,
        **panel_context(ctx.conn, env["id"]),
    )


@scoped.post("/{slug}/webhooks")
def add_environment_webhook(
    project: str,
    slug: str,
    ctx: Admin,
    name: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    fires_on: Annotated[str, Form()] = "success",
) -> Response:
    env = _environment(ctx.conn, project, slug)
    form, checked, errs = _check(ctx, env["id"], name, url, fires_on)
    if not errs and _create(ctx, env["id"], form, checked) is None:
        errs = {"name": "This environment already has a webhook with that name."}
    if errs:
        return _environment_tab(ctx, project, slug, errors=errs, form=form, status=422)
    return RedirectResponse(f"{ctx.env_path(project, slug)}/settings/webhooks", status_code=303)


@router.post("/webhooks/{webhook_id}/delete")
def remove_webhook(webhook_id: int, ctx: Operator, back: Annotated[str, Form()] = "") -> Response:
    """Remove a webhook from its environment, for every job that calls it."""
    row = ctx.conn.execute(
        "delete from webhooks h where id = %s returning h.environment_id, h.name, h.host,"
        " (select p.slug from environments e join projects p on p.id = e.project_id where e.id = h.environment_id)"
        " as project_slug, (select slug from environments e where e.id = h.environment_id) as slug",
        (webhook_id,),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "webhook.remove",
        "environment",
        row["environment_id"],
        {"name": row["name"], "host": row["host"]},
    )
    default = f"{ctx.env_path(row['project_slug'], row['slug'])}/settings/webhooks"
    return RedirectResponse(back if back and BACK.match(back) else default, status_code=303)
