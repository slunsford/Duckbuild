"""Alert recipients and the email settings page."""

from typing import Annotated

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duck_wrangler import alerts, audit, sealing
from duck_wrangler.db import Conn
from duck_wrangler.web.context import Admin, Ctx, NotFound, Operator
from duck_wrangler.web.routes_admin import EMAIL
from duck_wrangler.web.routes_runs import _environment, _job

router = APIRouter()


def recipients_for(conn: Conn, *, environment_id: int | None = None, job_id: int | None = None):
    return conn.execute(
        "select id, email from alert_recipients where environment_id = %s or job_id = %s order by lower(email)",
        (environment_id, job_id),
    ).fetchall()


def _add(ctx: Ctx, email: str, *, environment_id: int | None, job_id: int | None, back: str) -> Response:
    email = email.strip().lower()
    if not alerts.valid_email(email):
        return RedirectResponse(f"{back}?recipient_error=invalid#alerts", status_code=303)
    ctx.conn.execute(
        "insert into alert_recipients (environment_id, job_id, email) values (%s, %s, %s) on conflict do nothing",
        (environment_id, job_id, email),
    )
    assert ctx.user is not None
    target = ("environment", environment_id) if environment_id else ("job", job_id)
    audit.record(ctx.conn, ctx.user["id"], "alert_recipient.add", *target, {"email": email})
    return RedirectResponse(f"{back}#alerts", status_code=303)


@router.post("/environments/{slug}/recipients")
def add_environment_recipient(slug: str, ctx: Operator, email: Annotated[str, Form()]) -> Response:
    env = _environment(ctx.conn, slug)
    return _add(ctx, email, environment_id=env["id"], job_id=None, back=f"/environments/{slug}/edit/alerts")


@router.post("/jobs/{job_id}/recipients")
def add_job_recipient(job_id: int, ctx: Operator, email: Annotated[str, Form()]) -> Response:
    _job(ctx.conn, job_id)
    return _add(ctx, email, environment_id=None, job_id=job_id, back=f"/jobs/{job_id}/edit/alerts")


@router.get("/jobs/{job_id}/edit/alerts")
def edit_job_alerts(job_id: int, ctx: Operator) -> Response:
    job = _job(ctx.conn, job_id)
    return ctx.render(
        "jobs/alerts.html",
        job=job,
        tab="alerts",
        recipients=recipients_for(ctx.conn, job_id=job_id),
        inherited_recipients=recipients_for(ctx.conn, environment_id=job["environment_id"]),
        recipients_url=f"/jobs/{job_id}/recipients",
    )


@router.post("/recipients/{recipient_id}/delete")
def remove_recipient(recipient_id: int, ctx: Operator) -> Response:
    row = ctx.conn.execute(
        "delete from alert_recipients r where id = %s returning r.email, r.job_id, r.environment_id,"
        " (select slug from environments e where e.id = r.environment_id) as slug",
        (recipient_id,),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    target = ("job", row["job_id"]) if row["job_id"] else ("environment", row["environment_id"])
    audit.record(ctx.conn, ctx.user["id"], "alert_recipient.remove", *target, {"email": row["email"]})
    back = (
        f"/jobs/{row['job_id']}/edit/alerts" if row["job_id"] else f"/environments/{row['slug']}/edit/alerts"
    )
    return RedirectResponse(f"{back}#alerts", status_code=303)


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
        " a.kind, a.subject, a.created_at, a.run_id"
        " from alert_deliveries d join alerts a on a.id = d.alert_id order by d.id desc limit 50"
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
            ctx, error="DUCK_WRANGLER_SECRETS_PUBLIC_KEY isn't set on the web service.", status=422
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
