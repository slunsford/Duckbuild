"""The GitHub App: where webhooks arrive, and the settings page that connects it."""

import re
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from duckbuild import audit, checks, runs, sealing, webhooks
from duckbuild.db import Conn
from duckbuild.github import GitHubError, private_key
from duckbuild.web.context import Admin, Ctx, get_conn

router = APIRouter()

# GitHub's payloads are well under this; anything bigger isn't one.
MAX_BODY = 2 * 1024 * 1024
# The deliveries waiting for the worker. Nothing here is verified yet, so the table can't be allowed to grow.
MAX_PENDING = 500
APP_ID = re.compile(r"^[0-9]{1,20}$")


@router.post("/webhooks/github")
async def receive_webhook(request: Request, conn: Annotated[Conn, Depends(get_conn)]) -> Response:
    """Store a delivery as it arrived. The worker checks its signature, because only it can read the secret."""
    configured = conn.execute("select github_webhook_secret_id is not null as set from instance").fetchone()
    if configured is None or not configured["set"]:
        return PlainTextResponse("Not set up.", status_code=404)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        return PlainTextResponse("Too large.", status_code=413)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return PlainTextResponse("Too large.", status_code=413)
    event = request.headers.get("x-github-event", "")
    delivery = request.headers.get("x-github-delivery", "")
    if not event or not 0 < len(delivery) <= 100:
        return PlainTextResponse("Not a GitHub delivery.", status_code=400)
    if event not in webhooks.EVENTS:
        return Response(status_code=204)
    # Unverified, but this only decides what to drop: the worker checks what's kept.
    if event in webhooks.CHECK_EVENTS and b'"rerequested"' not in body:
        return Response(status_code=204)
    pending = conn.execute("select count(*) as n from webhook_deliveries where status = 'pending'").fetchone()
    if pending and pending["n"] >= MAX_PENDING:
        return PlainTextResponse("Busy.", status_code=429)
    conn.execute(
        "insert into webhook_deliveries (delivery_id, event, signature, body) values (%s, %s, %s, %s)"
        " on conflict (delivery_id) do nothing",
        (delivery, event, request.headers.get("x-hub-signature-256"), bytes(body)),
    )
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    return PlainTextResponse("Received.", status_code=202)


# Settings

# All of them are under "Repository permissions" in the app's settings, in the order GitHub lists them.
PERMISSIONS = [
    ("Checks", "Read and write", "report a run as a check on the pull request"),
    (
        "Contents",
        "Read-only",
        "read the repository, including a private one, and receive push and release events",
    ),
    ("Deployments", "Read and write", "show what each environment runs as a deployment"),
    ("Metadata", "Read-only", "required, and already set"),
    ("Pull requests", "Read and write", "keep one summary comment up to date"),
]


def _page(
    ctx: Ctx,
    *,
    new_secret: str | None = None,
    error: str | None = None,
    values: dict[str, str] | None = None,
    status: int = 200,
) -> Response:
    state = ctx.conn.execute(
        "select i.github_app_id, k.created_at as key_set_at, w.created_at as secret_set_at, w.hint as secret_hint"
        " from instance i left join secrets k on k.id = i.github_key_secret_id"
        " left join secrets w on w.id = i.github_webhook_secret_id"
    ).fetchone()
    assert state is not None
    deliveries = ctx.conn.execute(
        "select event, received_at, status, note from webhook_deliveries order by id desc limit 20"
    ).fetchall()
    return ctx.render(
        "admin/github.html",
        state=state,
        values=values if values is not None else {"app_id": state["github_app_id"] or ""},
        deliveries=deliveries,
        webhook_url=f"{ctx.settings.base_url}/webhooks/github",
        permissions=PERMISSIONS,
        new_secret=new_secret,
        error=error,
        check=_check_state(ctx),
        status_code=status,
    )


@router.get("/admin/github")
def github_page(ctx: Admin) -> Response:
    return _page(ctx)


def _check(ctx: Ctx) -> Response:
    return ctx.render("admin/_github_check.html", check=_check_state(ctx))


def _check_state(ctx: Ctx) -> dict[str, Any]:
    row = ctx.conn.execute(
        "select github_app_id, github_key_secret_id, github_check_requested_at, github_check_started_at,"
        " github_checked_at, github_check from instance"
    ).fetchone()
    assert row is not None
    return row


@router.get("/admin/github/check")
def github_check(ctx: Admin) -> Response:
    return _check(ctx)


@router.post("/admin/github/check")
def validate_github(ctx: Admin) -> Response:
    checks.request_github(ctx.conn)
    if ctx.request.headers.get("HX-Request"):
        return _check(ctx)
    return RedirectResponse("/admin/github", status_code=303)


def _seal(ctx: Ctx, purpose: str, plaintext: str) -> int:
    assert ctx.user is not None and ctx.settings.secrets_public_key
    row = ctx.conn.execute(
        "insert into secrets (purpose, sealed, hint, created_by) values (%s, %s, %s, %s) returning id",
        (
            purpose,
            sealing.seal(ctx.settings.secrets_public_key, plaintext),
            sealing.hint(plaintext),
            ctx.user["id"],
        ),
    ).fetchone()
    assert row is not None
    return row["id"]


@router.post("/admin/github/app")
def save_app(
    ctx: Admin, app_id: Annotated[str, Form()], private_key_pem: Annotated[str, Form()] = ""
) -> Response:
    app_id, pem = app_id.strip(), private_key_pem.strip()
    values = {"app_id": app_id}
    if not APP_ID.match(app_id):
        return _page(
            ctx, error="The app ID is the number on the app's settings page.", values=values, status=422
        )
    current = ctx.conn.execute("select github_key_secret_id from instance").fetchone()
    assert current is not None
    if not pem and current["github_key_secret_id"] is None:
        return _page(ctx, error="Paste the app's private key (the .pem file).", values=values, status=422)
    if pem:
        try:
            private_key(pem)
        except GitHubError as e:
            return _page(ctx, error=str(e), values=values, status=422)
        if not ctx.settings.secrets_public_key:
            return _page(
                ctx,
                error="DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service.",
                values=values,
                status=422,
            )
        new_key = _seal(ctx, "github_app_key", pem)
        ctx.conn.execute("update instance set github_key_secret_id = %s", (new_key,))
        if current["github_key_secret_id"]:
            ctx.conn.execute("delete from secrets where id = %s", (current["github_key_secret_id"],))
    ctx.conn.execute("update instance set github_app_id = %s", (app_id,))
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "instance.github_app",
        "instance",
        None,
        {"app_id": app_id, "key_replaced": bool(pem)},
    )
    checks.request_github(ctx.conn)
    return RedirectResponse("/admin/github", status_code=303)


@router.post("/admin/github/webhook-secret")
def new_webhook_secret(ctx: Admin) -> Response:
    """Make a webhook secret and show it once. GitHub needs it; it can't be read back from here."""
    if not ctx.settings.secrets_public_key:
        return _page(ctx, error="DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service.", status=422)
    old = ctx.conn.execute("select github_webhook_secret_id from instance").fetchone()
    assert old is not None
    secret = secrets.token_hex(32)
    ctx.conn.execute(
        "update instance set github_webhook_secret_id = %s", (_seal(ctx, "github_webhook_secret", secret),)
    )
    if old["github_webhook_secret_id"]:
        ctx.conn.execute("delete from secrets where id = %s", (old["github_webhook_secret_id"],))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "instance.github_webhook_secret", "instance")
    return _page(ctx, new_secret=secret)
