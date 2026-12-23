"""First-install setup, sign-in with passkeys, invites and the account page."""

import hashlib
import json
import secrets
from typing import Annotated

from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from duckbuild import (
    audit,
    auth,
    branding,
    entra,
    oauth,
    oidc,
    passkeys,
    personal_tokens,
    push,
    tokens,
    updates,
)
from duckbuild.passkeys import CEREMONY_COOKIE, PasskeyError
from duckbuild.web import routes_local
from duckbuild.web.context import Ctx, NotFound, Operator, Public, Viewer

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
    if ctx.instance["sign_in_method"] != "passkeys":
        return _error("This instance signs in with single sign-on.", 409)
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


# An admin with no passkey, after `duckbuild use-passkeys`: a one-time link adds one to their account


@router.get("/recover/{token}")
def recover_page(token: str, ctx: Public) -> Response:
    recovery = auth.open_recovery(ctx.conn, token)
    status = 200 if recovery and ctx.instance["sign_in_method"] == "passkeys" else 404
    return ctx.render("auth/recover.html", recovery=recovery, token=token, status_code=status)


@router.post("/recover/{token}/options")
def recover_options(token: str, ctx: Public) -> Response:
    if ctx.instance["sign_in_method"] != "passkeys":
        return _error("This instance signs in with single sign-on.", 409)
    recovery = auth.open_recovery(ctx.conn, token)
    if recovery is None:
        return _error("This link has expired or was already used.", 404)
    ceremony_id, options = passkeys.begin_registration(
        ctx.conn,
        ctx.settings,
        instance_name=ctx.instance["name"],
        purpose="recover",
        context={"recovery_token": token},
        webauthn_id=bytes(recovery["webauthn_id"]),
        email=recovery["email"],
        display_name=recovery["display_name"],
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
        ceremony = passkeys.take(
            ctx.conn, request.cookies.get(CEREMONY_COOKIE), ("setup", "invite", "add", "recover")
        )
        verified = passkeys.finish_registration(ctx.settings, ceremony, credential)
    except PasskeyError as e:
        return _error(str(e))
    transports = json.loads(credential).get("response", {}).get("transports", []) or []
    context = ceremony["context"]
    webauthn_id = bytes.fromhex(context["webauthn_id"])

    if ceremony["purpose"] == "add":
        if ctx.user is None or ctx.user["id"] != context["user_id"]:
            return _error("Sign in again to add a passkey.", 403)
        passkeys.save_passkey(ctx.conn, ctx.settings, ctx.user["id"], verified, transports)
        audit.record(ctx.conn, ctx.user["id"], "passkey.add", "user", ctx.user["id"])
        return JSONResponse({"redirect": "/account/passkeys"})

    if ceremony["purpose"] == "recover":
        recovery = auth.open_recovery(ctx.conn, context["recovery_token"], lock=True)
        if recovery is None or ctx.instance["sign_in_method"] != "passkeys":
            return _error("This link has expired or was already used.", 404)
        ctx.conn.execute(
            "update passkey_recoveries set used_at = now() where token_hash = %s", (recovery["token_hash"],)
        )
        passkeys.save_passkey(ctx.conn, ctx.settings, recovery["user_id"], verified, transports)
        audit.record(ctx.conn, recovery["user_id"], "passkey.recover", "user", recovery["user_id"])
        response = JSONResponse({"redirect": "/account/passkeys"})
        _set_session(response, ctx, auth.create_session(ctx.conn, recovery["user_id"]))
        response.delete_cookie(CEREMONY_COOKIE)
        return response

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
    if invite is None:
        updates.set_recipient(ctx.conn, user["id"], True)
    passkeys.save_passkey(ctx.conn, ctx.settings, user["id"], verified, transports)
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
    if ctx.instance["sign_in_method"] == "oidc" and not oidc.passkey_allowed(ctx.conn, ctx.instance, user_id):
        name = oidc.provider_name(ctx.instance)
        return _error(
            f"Sign in with {name} first. A passkey works for {oidc.PASSKEY_WINDOW.days} days after you last"
            f" sign in with {name}.",
            403,
        )
    ctx.conn.execute("update users set last_sign_in_at = now() where id = %s", (user_id,))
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


# Account: a shared header (photo, name, Sign Out) over four tabs, each its own page.

TABS = {
    "api": "/account",
    "local": "/account/local",
    "notifications": "/account/notifications",
    "passkeys": "/account/passkeys",
}


def _shows_local(ctx: Ctx) -> bool:
    """Local Development is for operators, and for anyone who still has a MotherDuck token to remove."""
    assert ctx.user is not None
    return ctx.can("operator") or bool(personal_tokens.for_user(ctx.conn, ctx.user["id"]))


def _tab(ctx: Ctx, tab: str) -> str:
    """The tab a photo change came from, to go back to; API & Agents for one it doesn't know or can't show."""
    return tab if tab in TABS and (tab != "local" or _shows_local(ctx)) else "api"


def _account_page(ctx: Ctx, tab: str, *, photo_errors=(), status: int = 200, **values) -> Response:
    assert ctx.user is not None
    shows_local = _shows_local(ctx)
    if tab == "local" and not shows_local:
        raise NotFound()
    shown = {
        "passkeys": _passkeys_tab,
        "notifications": _notifications_tab,
        "api": _api_tab,
        "local": _local_tab,
    }
    return ctx.render(
        f"account/{tab}.html",
        tab=tab,
        shows_local=shows_local,
        photo_errors=list(photo_errors),
        status_code=status,
        **shown[tab](ctx, **values),
    )


def _passkeys_tab(ctx: Ctx, rename: int | None = None) -> dict:
    assert ctx.user is not None
    keys = ctx.conn.execute(
        "select id, label, aaguid, rp_id, created_at, last_used_at from passkeys where user_id = %s"
        " order by created_at",
        (ctx.user["id"],),
    ).fetchall()
    # A passkey works only on the host it was made for, so one from before a move can go, but not the last that works.
    usable = sum(key["rp_id"] == ctx.settings.rp_id for key in keys)
    sso = ctx.instance["sign_in_method"] == "oidc"
    for key in keys:
        key["provider"] = passkeys.provider(key["aaguid"])
        key["here"] = key["rp_id"] == ctx.settings.rp_id
        key["removable"] = sso or not key["here"] or usable > 1
    # Under single sign-on, when this person's passkeys stop working unless they sign in at the provider again.
    passkeys_until = None
    if sso:
        me = ctx.conn.execute(
            "select oidc_signed_in_at from users where id = %s and oidc_issuer = %s",
            (ctx.user["id"], ctx.instance["oidc_issuer"]),
        ).fetchone()
        if me and me["oidc_signed_in_at"]:
            passkeys_until = me["oidc_signed_in_at"] + oidc.PASSKEY_WINDOW
    return {
        "passkeys": keys,
        "passkeys_until": passkeys_until,
        "passkey_days": oidc.PASSKEY_WINDOW.days,
        "renaming": rename,
    }


def _notifications_tab(ctx: Ctx) -> dict:
    assert ctx.user is not None
    return {
        "push_devices": push.devices(ctx.conn, ctx.user["id"]),
        "push_key": push.public_key(ctx.conn, ctx.settings),
    }


def _api_tab(
    ctx: Ctx,
    token_form: dict | None = None,
    token_errors: dict | None = None,
    new_token: dict | None = None,
    token_edit: dict | None = None,
) -> dict:
    assert ctx.user is not None
    return {
        "api_tokens": tokens.for_user(ctx.conn, ctx.user["id"]),
        "connected_apps": oauth.connected_apps(ctx.conn, ctx.user["id"]),
        "entra_apps": entra.connected(ctx.conn, ctx.user["id"]),
        "token_scopes": tokens.scopes_for(ctx.user["role"]),
        "token_expiry": tokens.EXPIRY_DAYS,
        "token_form": token_form or tokens.blank_form(ctx.user["role"]),
        "token_errors": token_errors or {},
        "new_token": new_token,
        # An edit that came back with errors, by the token's id.
        "token_edit": token_edit or {},
    }


def _local_tab(ctx: Ctx, motherduck_form: dict | None = None, motherduck_errors: dict | None = None) -> dict:
    assert ctx.user is not None
    # The current project's profile, so a developer can set up their machine from here. Viewers don't build the
    # project, so they aren't offered it.
    developing = routes_local.profile_for(ctx, ctx.project) if ctx.project and ctx.can("operator") else None
    return {
        "motherduck_tokens": personal_tokens.for_user(ctx.conn, ctx.user["id"]),
        "motherduck_form": motherduck_form or {"reach": "all", "projects": []},
        "motherduck_errors": motherduck_errors or {},
        **(developing or {}),
    }


@router.get("/account")
def account_page(ctx: Viewer) -> Response:
    return _account_page(ctx, "api")


@router.get("/account/api")
def api_page() -> Response:
    """The tab's own address before it became the one the page opens on; links to it, anchors and all, still work."""
    return RedirectResponse("/account", status_code=308)


@router.get("/account/passkeys")
def passkeys_page(ctx: Viewer, rename: int | None = None) -> Response:
    return _account_page(ctx, "passkeys", rename=rename)


@router.get("/account/notifications")
def notifications_page(ctx: Viewer) -> Response:
    return _account_page(ctx, "notifications")


@router.get("/account/local")
def local_page(ctx: Viewer) -> Response:
    return _account_page(ctx, "local")


# API tokens, for agents and apps. A token is shown once, here, right after it's made.


@router.post("/account/tokens")
async def create_token(ctx: Viewer) -> Response:
    assert ctx.user is not None
    data = await ctx.request.form()
    form = {k: str(v) for k, v in data.items()}
    values, errs = tokens.validate(
        form,
        ctx.user["role"],
        [str(v) for v in data.getlist("projects")],
        {p["id"] for p in ctx.projects},
    )
    if errs:
        return _account_page(ctx, "api", token_form=values, token_errors=errs, status=422)
    row, secret = tokens.create(
        ctx.conn,
        ctx.user["id"],
        values["label"],
        values["control_scope"],
        int(values["expires"]) if values["expires"] else None,
        values["projects"] or None,
        query=values["query"],
    )
    # Rendered rather than redirected, so the token is never in a URL or a later page.
    return _account_page(ctx, "api", new_token={"secret": secret, **row})


@router.post("/account/tokens/{token_id}")
async def update_token(token_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    if not tokens.editable(ctx.conn, ctx.user["id"], token_id):
        raise NotFound()
    values, errs = tokens.validate(form, ctx.user["role"])
    if errs:
        return _account_page(
            ctx, "api", token_edit={"id": token_id, "form": values, "errors": errs}, status=422
        )
    if not tokens.update(
        ctx.conn, ctx.user["id"], token_id, values["label"], values["control_scope"], values["query"]
    ):
        raise NotFound()
    return RedirectResponse("/account#api-tokens", status_code=303)


@router.post("/account/tokens/{token_id}/revoke")
def revoke_token(token_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    row = tokens.revoke(ctx.conn, ctx.user["id"], token_id)
    if row is None:
        raise NotFound()
    return RedirectResponse(
        "/account#connected-apps" if row["oauth_client_id"] or row["entra_app_id"] else "/account#api-tokens",
        status_code=303,
    )


@router.post("/account/tokens/{token_id}/allow")
def allow_entra_app(token_id: int, ctx: Viewer) -> Response:
    """Let an app the person revoked act for them with their Entra sign-in again."""
    assert ctx.user is not None
    if not entra.allow(ctx.conn, ctx.user["id"], token_id):
        raise NotFound()
    return RedirectResponse("/account#connected-apps", status_code=303)


# Their own MotherDuck tokens, for creating the databases they develop in.


async def _motherduck_form(ctx: Ctx, token_id: int | None = None) -> dict:
    """The submitted form, without the token itself, so it's never sent back. `limit` is None for every project."""
    data = await ctx.request.form()
    known = {str(p["id"]): p["id"] for p in ctx.projects}
    chosen = [known[str(v)] for v in data.getlist("projects") if str(v) in known]
    some = data.get("reach") == "some"
    return {
        "id": token_id,
        "name": str(data.get("name") or ""),
        "reach": "some" if some else "all",
        "projects": chosen,
        "limit": chosen if some else None,
    }


@router.post("/account/motherduck")
async def add_motherduck_token(ctx: Operator) -> Response:
    assert ctx.user is not None
    form = await _motherduck_form(ctx)
    token = str((await ctx.request.form()).get("token") or "")
    errs = personal_tokens.add(ctx.conn, ctx.settings, ctx.user["id"], form["name"], token, form["limit"])
    if errs:
        return _account_page(ctx, "local", motherduck_form=form, motherduck_errors=errs, status=422)
    return RedirectResponse("/account/local#motherduck", status_code=303)


@router.post("/account/motherduck/{token_id}")
async def update_motherduck_token(token_id: int, ctx: Operator) -> Response:
    assert ctx.user is not None
    form = await _motherduck_form(ctx, token_id)
    errs = personal_tokens.update(ctx.conn, ctx.user["id"], token_id, form["name"], form["limit"])
    if errs is None:
        raise NotFound()
    if errs:
        return _account_page(ctx, "local", motherduck_form=form, motherduck_errors=errs, status=422)
    return RedirectResponse("/account/local#motherduck", status_code=303)


@router.post("/account/motherduck/{token_id}/delete")
def remove_motherduck_token(token_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    if not personal_tokens.remove(ctx.conn, ctx.user["id"], token_id):
        raise NotFound()
    return RedirectResponse("/account/local#motherduck", status_code=303)


# A profile photo, shown wherever the person is: the sidebar, the tab bar, People.


@router.post("/account/photo")
async def upload_photo(file: UploadFile, ctx: Viewer, tab: Annotated[str, Form()] = "api") -> Response:
    assert ctx.user is not None
    tab = _tab(ctx, tab)
    result = branding.check_photo(await file.read(branding.MAX_UPLOAD_BYTES + 1))
    if not result.ok:
        return _account_page(ctx, tab, photo_errors=result.errors, status=422)
    photo = result.renditions[0]
    ctx.conn.execute(
        "insert into user_photos (user_id, content_type, data, source) values (%s, %s, %s, 'upload')"
        " on conflict (user_id) do update set content_type = excluded.content_type, data = excluded.data,"
        " source = 'upload', updated_at = now()",
        (ctx.user["id"], photo.content_type, photo.data),
    )
    version = hashlib.sha256(photo.data).hexdigest()[:10]
    ctx.conn.execute("update users set photo_version = %s where id = %s", (version, ctx.user["id"]))
    audit.record(ctx.conn, ctx.user["id"], "user.photo", "user", ctx.user["id"])
    return RedirectResponse(TABS[tab], status_code=303)


@router.post("/account/photo/remove")
def remove_photo(ctx: Viewer, tab: Annotated[str, Form()] = "api") -> Response:
    assert ctx.user is not None
    tab = _tab(ctx, tab)
    ctx.conn.execute("delete from user_photos where user_id = %s", (ctx.user["id"],))
    ctx.conn.execute("update users set photo_version = null where id = %s", (ctx.user["id"],))
    audit.record(ctx.conn, ctx.user["id"], "user.photo_remove", "user", ctx.user["id"])
    return RedirectResponse(TABS[tab], status_code=303)


@router.get("/avatars/{user_id}")
def photo(user_id: int, ctx: Viewer) -> Response:
    row = ctx.conn.execute(
        "select content_type, data from user_photos where user_id = %s", (user_id,)
    ).fetchone()
    if row is None:
        raise NotFound()
    # Linked with ?v=<hash of the photo>, so a new photo is a new URL; only signed-in people may load it.
    return Response(
        bytes(row["data"]),
        media_type=row["content_type"],
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/account/passkeys/{passkey_id}/rename")
def rename_passkey(passkey_id: int, ctx: Viewer, label: Annotated[str, Form()] = "") -> Response:
    assert ctx.user is not None
    key = ctx.conn.execute(
        "select aaguid from passkeys where id = %s and user_id = %s", (passkey_id, ctx.user["id"])
    ).fetchone()
    if key is None:
        raise NotFound()
    # A blank name goes back to the provider's, or to "Passkey" when the provider isn't known.
    known = passkeys.provider(key["aaguid"])
    label = passkeys.clean_label(label) or (
        passkeys.clean_label(known["name"]) if known else passkeys.DEFAULT_LABEL
    )
    ctx.conn.execute("update passkeys set label = %s where id = %s", (label, passkey_id))
    audit.record(ctx.conn, ctx.user["id"], "passkey.rename", "user", ctx.user["id"], {"label": label})
    return RedirectResponse("/account/passkeys", status_code=303)


@router.post("/account/passkeys/{passkey_id}/delete")
def delete_passkey(passkey_id: int, ctx: Viewer) -> Response:
    assert ctx.user is not None
    usable = ctx.conn.execute(
        "select count(*) filter (where rp_id = %s) as n, bool_or(id = %s and rp_id = %s) as this_one from passkeys"
        " where user_id = %s",
        (ctx.settings.rp_id, passkey_id, ctx.settings.rp_id, ctx.user["id"]),
    ).fetchone()
    # Under single sign-on a passkey is a spare, so the last one can go too. One made for a host the instance has
    # moved from can always go: it doesn't work here.
    if ctx.instance["sign_in_method"] == "passkeys" and usable and usable["this_one"] and usable["n"] <= 1:
        return RedirectResponse("/account/passkeys?error=last-passkey", status_code=303)
    deleted = ctx.conn.execute(
        "delete from passkeys where id = %s and user_id = %s returning id", (passkey_id, ctx.user["id"])
    ).fetchone()
    if deleted is None:
        raise NotFound()
    audit.record(ctx.conn, ctx.user["id"], "passkey.delete", "user", ctx.user["id"])
    return RedirectResponse("/account/passkeys", status_code=303)
