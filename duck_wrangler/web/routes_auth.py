"""First-install setup, sign-in with passkeys, invites and the account page."""

import json
import secrets
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from duck_wrangler import audit, auth, passkeys
from duck_wrangler.passkeys import CEREMONY_COOKIE, PasskeyError
from duck_wrangler.web.context import Ctx, NotFound, Public, Viewer

router = APIRouter()


def _set_session(response: Response, ctx: Ctx, token: str) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=int(auth.SESSION_LIFETIME.total_seconds()),
        httponly=True,
        secure=ctx.settings.secure_cookies,
        samesite="lax",
    )


def _options_response(ctx: Ctx, ceremony_id: str, options_json: str) -> Response:
    response = Response(options_json, media_type="application/json")
    response.set_cookie(
        CEREMONY_COOKIE,
        ceremony_id,
        max_age=int(passkeys.CEREMONY_LIFETIME.total_seconds()),
        httponly=True,
        secure=ctx.settings.secure_cookies,
        samesite="strict",
    )
    return response


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _safe_next(path: str | None) -> str:
    # Only same-site paths, never //host or a full URL.
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return "/"


def _clean_email(email: str) -> str:
    return email.strip().lower()


# Setup


@router.get("/setup")
def setup_page(ctx: Public) -> Response:
    if auth.setup_done(ctx.conn):
        return RedirectResponse("/", status_code=303)
    return ctx.render("auth/setup.html")


@router.post("/setup/options")
def setup_options(
    code: Annotated[str, Form()],
    email: Annotated[str, Form()],
    display_name: Annotated[str, Form()],
    ctx: Public,
) -> Response:
    if auth.setup_done(ctx.conn):
        return _error("This instance is already set up.", 409)
    if not auth.check_setup_code(ctx.conn, code):
        return _error("That code doesn't match. Use the latest code from the container log.", 403)
    email = _clean_email(email)
    if "@" not in email or not display_name.strip():
        return _error("Enter your email address and name.")
    ceremony_id, options = passkeys.begin_registration(
        ctx.conn,
        ctx.settings,
        instance_name=ctx.instance["name"],
        purpose="setup",
        context={"email": email, "display_name": display_name.strip()},
        webauthn_id=secrets.token_bytes(32),
        email=email,
        display_name=display_name.strip(),
    )
    return _options_response(ctx, ceremony_id, options)


# Invites


@router.get("/invite/{token}")
def invite_page(token: str, ctx: Public) -> Response:
    invite = auth.open_invite(ctx.conn, token)
    if invite is None:
        return ctx.render("auth/invite.html", invite=None, status_code=404)
    return ctx.render("auth/invite.html", invite=invite, token=token)


@router.post("/invite/{token}/options")
def invite_options(token: str, display_name: Annotated[str, Form()], ctx: Public) -> Response:
    invite = auth.open_invite(ctx.conn, token)
    if invite is None:
        return _error("This invite has expired or was already used.", 404)
    if not display_name.strip():
        return _error("Enter your name.")
    ceremony_id, options = passkeys.begin_registration(
        ctx.conn,
        ctx.settings,
        instance_name=ctx.instance["name"],
        purpose="invite",
        context={"invite_token": token, "display_name": display_name.strip()},
        webauthn_id=secrets.token_bytes(32),
        email=invite["email"],
        display_name=display_name.strip(),
    )
    return _options_response(ctx, ceremony_id, options)


# Adding another passkey to your own account


@router.post("/account/passkeys/options")
def add_passkey_options(ctx: Viewer) -> Response:
    assert ctx.user is not None
    row = ctx.conn.execute("select webauthn_id from users where id = %s", (ctx.user["id"],)).fetchone()
    assert row is not None
    existing = [
        bytes(r["credential_id"])
        for r in ctx.conn.execute("select credential_id from passkeys where user_id = %s", (ctx.user["id"],))
    ]
    ceremony_id, options = passkeys.begin_registration(
        ctx.conn,
        ctx.settings,
        instance_name=ctx.instance["name"],
        purpose="add",
        context={"user_id": ctx.user["id"]},
        webauthn_id=bytes(row["webauthn_id"]),
        email=ctx.user["email"],
        display_name=ctx.user["display_name"],
        exclude=existing,
    )
    return _options_response(ctx, ceremony_id, options)


# Finishing a registration, whichever way it began


@router.post("/passkeys/register")
async def register_passkey(request: Request, ctx: Public) -> Response:
    credential = (await request.body()).decode()
    try:
        ceremony = passkeys.take(ctx.conn, request.cookies.get(CEREMONY_COOKIE), ("setup", "invite", "add"))
        verified = passkeys.finish_registration(ctx.settings, ceremony, credential)
    except PasskeyError as e:
        return _error(str(e))
    transports = json.loads(credential).get("response", {}).get("transports", []) or []
    context = ceremony["context"]
    webauthn_id = bytes.fromhex(context["webauthn_id"])

    if ceremony["purpose"] == "add":
        if ctx.user is None or ctx.user["id"] != context["user_id"]:
            return _error("Sign in again to add a passkey.", 403)
        passkeys.save_passkey(ctx.conn, ctx.user["id"], verified, transports)
        audit.record(ctx.conn, ctx.user["id"], "passkey.add", "user", ctx.user["id"])
        return JSONResponse({"redirect": "/account"})

    if ceremony["purpose"] == "setup":
        instance = ctx.conn.execute("select setup_done_at from instance for update").fetchone()
        if instance is None or instance["setup_done_at"] is not None:
            return _error("This instance is already set up.", 409)
        email, role, invite = context["email"], "admin", None
    else:
        invite = auth.open_invite(ctx.conn, context["invite_token"], lock=True)
        if invite is None:
            return _error("This invite has expired or was already used.", 404)
        email, role = invite["email"], invite["role"]

    # Check before writing anything: an error response doesn't roll the transaction back.
    if ctx.conn.execute("select 1 from users where email = %s", (email,)).fetchone():
        return _error("Someone with that email address already has an account.", 409)
    if invite is None:
        ctx.conn.execute("update instance set setup_done_at = now(), setup_code_hash = null")
    else:
        ctx.conn.execute(
            "update invites set accepted_at = now() where token_hash = %s", (invite["token_hash"],)
        )
    user = ctx.conn.execute(
        "insert into users (email, display_name, role, webauthn_id) values (%s, %s, %s, %s) returning id",
        (email, context["display_name"], role, webauthn_id),
    ).fetchone()
    assert user is not None
    passkeys.save_passkey(ctx.conn, user["id"], verified, transports)
    audit.record(ctx.conn, user["id"], f"user.{ceremony['purpose']}", "user", user["id"], {"role": role})

    response = JSONResponse({"redirect": "/"})
    _set_session(response, ctx, auth.create_session(ctx.conn, user["id"]))
    response.delete_cookie(CEREMONY_COOKIE)
    return response


# Sign-in


@router.get("/login")
def login_page(ctx: Public, next: str | None = None) -> Response:
    if not auth.setup_done(ctx.conn):
        return RedirectResponse("/setup", status_code=303)
    if ctx.user is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    return ctx.render("auth/login.html", next=_safe_next(next))


@router.post("/passkeys/login/options")
def login_options(ctx: Public) -> Response:
    ceremony_id, options = passkeys.begin_login(ctx.conn, ctx.settings)
    return _options_response(ctx, ceremony_id, options)


@router.post("/passkeys/login")
async def login(ctx: Public, request: Request, next: str | None = None) -> Response:
    credential = (await request.body()).decode()
    try:
        ceremony = passkeys.take(ctx.conn, request.cookies.get(CEREMONY_COOKIE), ("login",))
        user_id = passkeys.finish_login(ctx.conn, ctx.settings, ceremony, credential)
    except PasskeyError as e:
        return _error(str(e))
    response = JSONResponse({"redirect": _safe_next(next)})
    _set_session(response, ctx, auth.create_session(ctx.conn, user_id))
    response.delete_cookie(CEREMONY_COOKIE)
    return response


@router.post("/logout")
def logout(request: Request, ctx: Public) -> Response:
    auth.end_session(ctx.conn, request.cookies.get(auth.SESSION_COOKIE))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


# Account


@router.get("/account")
def account_page(ctx: Viewer) -> Response:
    assert ctx.user is not None
    keys = ctx.conn.execute(
        "select id, label, created_at, last_used_at from passkeys where user_id = %s order by created_at",
        (ctx.user["id"],),
    ).fetchall()
    return ctx.render("account.html", passkeys=keys)


@router.post("/account/passkeys/{passkey_id}/delete")
def delete_passkey(passkey_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    count = ctx.conn.execute(
        "select count(*) as n from passkeys where user_id = %s", (ctx.user["id"],)
    ).fetchone()
    if count is None or count["n"] <= 1:
        return RedirectResponse("/account?error=last-passkey", status_code=303)
    deleted = ctx.conn.execute(
        "delete from passkeys where id = %s and user_id = %s returning id", (passkey_id, ctx.user["id"])
    ).fetchone()
    if deleted is None:
        raise NotFound()
    audit.record(ctx.conn, ctx.user["id"], "passkey.delete", "user", ctx.user["id"])
    return RedirectResponse("/account", status_code=303)
