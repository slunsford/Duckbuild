"""Alert recipients and the email settings page."""

import re
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duckbuild import alerts, audit, sealing
from duckbuild.db import Conn
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.routes_admin import EMAIL
from duckbuild.web.routes_runs import _environment, _job

router = APIRouter()
scoped = APIRouter(prefix="/{project}")  # Included after the other routers; see routes_environments.


def recipients_for(
    conn: Conn,
    *,
    project_id: int | None = None,
    environment_id: int | None = None,
    job_id: int | None = None,
    flight_id: int | None = None,
):
    return conn.execute(
        "select id, email from alert_recipients"
        " where project_id = %s or environment_id = %s or job_id = %s or flight_id = %s order by lower(email)",
        (project_id, environment_id, job_id, flight_id),
    ).fetchall()


# A job's alerts tab, or a flight's page.
BACK = re.compile(r"^/(jobs/\d+/settings/alerts|([a-z][a-z0-9_-]*/){1,2}flights/[^/?#\\]+)$")


def _back(value: str | None, default: str) -> str:
    """Where to return to: a job's alerts page named by the form, else the default. Never an arbitrary URL."""
    return value if value and BACK.match(value) else default


def _add(
    ctx: Ctx,
    email: str,
    *,
    environment_id: int | None,
    job_id: int | None,
    back: str,
    anchor: str = "alerts",
    flight_id: int | None = None,
    project: dict | None = None,
) -> Response:
    email = email.strip().lower()
    if not alerts.valid_email(email):
        return RedirectResponse(f"{back}?recipient_error=invalid&in={anchor}#{anchor}", status_code=303)
    ctx.conn.execute(
        "insert into alert_recipients (project_id, environment_id, job_id, flight_id, email)"
        " values (%s, %s, %s, %s, %s) on conflict do nothing",
        (project["id"] if project else None, environment_id, job_id, flight_id, email),
    )
    assert ctx.user is not None
    target = (
        ("project", project["slug"])
        if project
        else ("environment", environment_id)
        if environment_id
        else ("flight", flight_id)
        if flight_id
        else ("job", job_id)
    )
    audit.record(ctx.conn, ctx.user["id"], "alert_recipient.add", *target, {"email": email})
    return RedirectResponse(f"{back}#{anchor}", status_code=303)


@scoped.post("/{slug}/recipients")
def add_environment_recipient(project: str, slug: str, ctx: Admin, email: Annotated[str, Form()]) -> Response:
    env = _environment(ctx.conn, project, slug)
    return _add(
        ctx,
        email,
        environment_id=env["id"],
        job_id=None,
        back=f"{ctx.env_path(project, slug)}/settings/alerts",
    )


# Operators can't open an environment's pages, so a job's alerts tab edits the environment-wide recipients too.
@router.post("/recipients/environment/{environment_id}")
def add_environment_recipient_from_job(
    environment_id: int, ctx: Operator, email: Annotated[str, Form()], back: Annotated[str, Form()] = ""
) -> Response:
    if not ctx.conn.execute("select 1 from environments where id = %s", (environment_id,)).fetchone():
        raise NotFound()
    return _add(
        ctx, email, environment_id=environment_id, job_id=None, back=_back(back, "/"), anchor="env-alerts"
    )


def _project_row(ctx: Ctx, *, slug: str | None = None, project_id: int | None = None) -> dict:
    row = ctx.conn.execute(
        "select id, slug from projects where slug = %s or id = %s", (slug, project_id)
    ).fetchone()
    if row is None:
        raise NotFound()
    return row


@router.post("/admin/projects/{slug}/recipients")
def add_project_recipient(slug: str, ctx: Admin, email: Annotated[str, Form()]) -> Response:
    project = _project_row(ctx, slug=slug)
    return _add(
        ctx,
        email,
        environment_id=None,
        job_id=None,
        project=project,
        back=f"/admin/projects/{slug}",
        anchor="project-alerts",
    )


# Likewise for the project-wide recipients, since only admins open a project's page.
@router.post("/recipients/project/{project_id}")
def add_project_recipient_from_job(
    project_id: int, ctx: Operator, email: Annotated[str, Form()], back: Annotated[str, Form()] = ""
) -> Response:
    project = _project_row(ctx, project_id=project_id)
    return _add(
        ctx,
        email,
        environment_id=None,
        job_id=None,
        project=project,
        back=_back(back, "/"),
        anchor="project-alerts",
    )


@router.post("/jobs/{job_id}/recipients")
def add_job_recipient(job_id: int, ctx: Operator, email: Annotated[str, Form()]) -> Response:
    _job(ctx.conn, job_id)
    return _add(ctx, email, environment_id=None, job_id=job_id, back=f"/jobs/{job_id}/settings/alerts")


@scoped.post("/{slug}/flights/{name}/recipients")
def add_flight_recipient(
    project: str, slug: str, name: str, ctx: Operator, email: Annotated[str, Form()]
) -> Response:
    flight = ctx.conn.execute(
        "select f.id from flights f join environments e on e.id = f.environment_id"
        " join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s and f.name = %s",
        (project, slug, name),
    ).fetchone()
    if flight is None:
        raise NotFound()
    back = f"{ctx.env_path(project, slug)}/flights/{quote(name, safe='')}"
    return _add(ctx, email, environment_id=None, job_id=None, flight_id=flight["id"], back=back)


@router.get("/jobs/{job_id}/settings/alerts")
def edit_job_alerts(job_id: int, ctx: Operator) -> Response:
    job = _job(ctx.conn, job_id)
    return ctx.render(
        "jobs/alerts.html",
        job=job,
        tab="alerts",
        recipients=recipients_for(ctx.conn, job_id=job_id),
        inherited_recipients=recipients_for(ctx.conn, environment_id=job["environment_id"]),
        project_recipients=recipients_for(ctx.conn, project_id=job["project_id"]),
        recipients_url=f"/jobs/{job_id}/recipients",
    )


@router.post("/recipients/{recipient_id}/delete")
def remove_recipient(recipient_id: int, ctx: Operator, back: Annotated[str, Form()] = "") -> Response:
    row = ctx.conn.execute(
        "delete from alert_recipients r where id = %s"
        " returning r.email, r.job_id, r.environment_id, r.flight_id, r.project_id,"
        " coalesce((select slug from projects where id = r.project_id),"
        "  (select p.slug from environments e join projects p on p.id = e.project_id"
        "   where e.id = coalesce(r.environment_id, (select environment_id from flights where id = r.flight_id))))"
        "  as project_slug,"
        " (select slug from environments e"
        "  where e.id = coalesce(r.environment_id, (select environment_id from flights where id = r.flight_id)))"
        "  as slug,"
        " (select name from flights where id = r.flight_id) as flight_name",
        (recipient_id,),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    target = (
        ("job", row["job_id"])
        if row["job_id"]
        else ("flight", row["flight_id"])
        if row["flight_id"]
        else ("project", row["project_slug"])
        if row["project_id"]
        else ("environment", row["environment_id"])
    )
    audit.record(ctx.conn, ctx.user["id"], "alert_recipient.remove", *target, {"email": row["email"]})
    if row["job_id"]:
        default = f"/jobs/{row['job_id']}/settings/alerts"
    elif row["flight_id"]:
        default = (
            f"{ctx.env_path(row['project_slug'], row['slug'])}/flights/{quote(row['flight_name'], safe='')}"
        )
    elif row["project_id"]:
        default = f"/admin/projects/{row['project_slug']}"
    else:
        default = f"{ctx.env_path(row['project_slug'], row['slug'])}/settings/alerts"
    anchor = (
        "alerts"
        if row["job_id"] or row["flight_id"]
        else "project-alerts"
        if row["project_id"]
        else "env-alerts"
    )
    return RedirectResponse(f"{_back(back, default)}#{anchor}", status_code=303)


# Email settings


def _email_page(
    ctx: Ctx,
    *,
    error: str | None = None,
    notice: str | None = None,
    sender_error: str | None = None,
    sender_value: str | None = None,
    status: int = 200,
):
    key = ctx.conn.execute(
        "select s.hint, s.created_at from instance i join secrets s on s.id = i.resend_secret_id"
    ).fetchone()
    deliveries = ctx.conn.execute(
        "select d.email, d.status::text as status, d.attempts, d.last_error, d.sent_at, d.next_attempt_at,"
        " a.kind, a.subject, a.created_at, r.number as run_number, p.slug as project_slug"
        " from alert_deliveries d join alerts a on a.id = d.alert_id left join runs r on r.id = a.run_id"
        " left join projects p on p.id = r.project_id order by d.id desc limit 50"
    ).fetchall()
    return ctx.render(
        "admin/email.html",
        key=key,
        deliveries=deliveries,
        error=error,
        notice=notice,
        sender_error=sender_error,
        sender_value=sender_value,
        status_code=status,
    )


@router.get("/admin/email")
def email_page(ctx: Admin) -> Response:
    sent = ctx.request.query_params.get("test")
    return _email_page(
        ctx, notice="Test email queued. The worker sends it within a few seconds." if sent else None
    )


@router.post("/admin/email/key")
def set_resend_key(ctx: Admin, api_key: Annotated[str, Form()]) -> Response:
    api_key = api_key.strip()
    if not api_key:
        return _email_page(ctx, error="Paste a Resend API key.", status=422)
    if not ctx.settings.secrets_public_key:
        return _email_page(
            ctx, error="DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service.", status=422
        )
    assert ctx.user is not None
    secret = ctx.conn.execute(
        "insert into secrets (purpose, sealed, hint, created_by) values ('resend_api_key', %s, %s, %s) returning id",
        (sealing.seal(ctx.settings.secrets_public_key, api_key), sealing.hint(api_key), ctx.user["id"]),
    ).fetchone()
    assert secret is not None
    old = ctx.conn.execute("select resend_secret_id from instance").fetchone()
    ctx.conn.execute("update instance set resend_secret_id = %s", (secret["id"],))
    if old and old["resend_secret_id"]:
        ctx.conn.execute("delete from secrets where id = %s", (old["resend_secret_id"],))
    audit.record(ctx.conn, ctx.user["id"], "instance.resend_key.set", "instance")
    return RedirectResponse("/admin/email", status_code=303)


@router.post("/admin/email/sender")
def set_sender(ctx: Admin, sender_address: Annotated[str, Form()] = "") -> Response:
    address = sender_address.strip()
    if address and not EMAIL.match(address):
        return _email_page(ctx, sender_error="An email address.", sender_value=address, status=422)
    assert ctx.user is not None
    old = ctx.instance["sender_address"]
    if (address or None) != old:
        ctx.conn.execute("update instance set sender_address = %s", (address or None,))
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "instance.sender",
            "instance",
            None,
            {"sender_address": {"from": old, "to": address or None}},
        )
    return RedirectResponse("/admin/email", status_code=303)


@router.post("/admin/email/test")
def send_test(ctx: Admin) -> Response:
    assert ctx.user is not None
    alerts.create_alert(
        ctx.conn, alerts.test_message(ctx.conn, ctx.settings.base_url), to=[ctx.user["email"]]
    )
    audit.record(ctx.conn, ctx.user["id"], "alert.test", "instance")
    return RedirectResponse("/admin/email?test=1", status_code=303)
