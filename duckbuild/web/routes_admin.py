"""Instance administration: branding, people and the audit log."""

import re
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from psycopg import sql

from duckbuild import audit, auth, branding, directory, hosts, invites, service_accounts, tokens
from duckbuild.api.registry import RATE_LIMIT_MAX
from duckbuild.oidc import OIDCError
from duckbuild.web.context import Admin, Ctx, NotFound, Public

router = APIRouter(prefix="/admin")

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# Branding


def _branding_page(ctx: Ctx, *, values=None, errors=None, upload_errors=None, status: int = 200) -> Response:
    images = ctx.conn.execute("select kind, width, height from brand_images").fetchall()
    built_in = branding.built_in_icon(ctx.instance)
    return ctx.render(
        "admin/branding.html",
        values=values or ctx.instance,
        errors=errors or {},
        upload_errors=upload_errors or {},
        built_in_icons=branding.BUILT_IN_ICONS,
        built_in_icon=built_in,
        default_accent=(built_in and built_in.accent) or branding.DEFAULT_ACCENT,
        warnings={i["kind"]: branding.image_warnings(**i) for i in images},
        status_code=status,
    )


@router.get("/branding")
def branding_page(ctx: Admin) -> Response:
    return _branding_page(ctx)


@router.post("/branding")
async def save_branding(ctx: Admin) -> Response:
    form = await ctx.request.form()
    name = str(form.get("name") or "").strip()
    if not 1 <= len(name) <= 60:
        return _branding_page(
            ctx,
            values={**ctx.instance, "name": name},
            errors={"name": "Between 1 and 60 characters."},
            status=422,
        )
    if name != ctx.instance["name"]:
        ctx.conn.execute("update instance set name = %s", (name,))
        assert ctx.user is not None
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "instance.branding",
            "instance",
            None,
            {"name": {"from": ctx.instance["name"], "to": name}},
        )
    return RedirectResponse("/admin/branding?saved=1", status_code=303)


@router.post("/branding/accent")
async def save_accent(ctx: Admin, accent_color: Annotated[str, Form()]) -> Response:
    """Saved as soon as it's set, from the color input itself; the reply is the note shown beside it."""
    color = accent_color.strip().lower()
    if not HEX_COLOR.match(color):
        return Response("A hex color such as #0b6a94.", status_code=422)
    if color != ctx.instance["accent_color"]:
        ctx.conn.execute("update instance set accent_color = %s", (color,))
        assert ctx.user is not None
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "instance.branding",
            "instance",
            None,
            {"accent_color": {"from": ctx.instance["accent_color"], "to": color}},
        )
    saved = "Saved."
    if not ctx.instance["og_image_version"]:
        # The OpenGraph Image on the page is made with this color, so it's swapped for the new one.
        url = branding.og_image_url({**ctx.instance, "accent_color": color})
        saved += f'<img id="og_image_current" src="{url}" alt="" hx-swap-oob="true">'
    return HTMLResponse(saved)


# Branding images: an upload that passes its checks is live straight away.

IMAGE_CHECKS = {"icon": branding.check_icon, "og_image": branding.check_og_image}


@router.post("/branding/{kind}/upload")
async def upload_image(kind: str, file: UploadFile, ctx: Admin) -> Response:
    if kind not in IMAGE_CHECKS:
        raise NotFound()
    result = IMAGE_CHECKS[kind](await file.read(branding.MAX_UPLOAD_BYTES + 1))
    if not result.ok:
        return _branding_page(ctx, upload_errors={kind: result.errors}, status=422)
    _save_image(ctx, kind, result.renditions[0])
    return RedirectResponse("/admin/branding", status_code=303)


@router.post("/branding/icon/pick")
def pick_icon(ctx: Admin, icon: Annotated[str, Form()]) -> Response:
    """Use one of the built-in icons."""
    picked = next((i for i in branding.BUILT_IN_ICONS if i.name == icon), None)
    if picked is None:
        raise NotFound()
    if ctx.instance["icon_version"]:
        remove_image("icon", ctx)
    before = ctx.instance["built_in_icon"]
    name = None if picked is branding.DEFAULT_ICON else picked.name
    ctx.conn.execute("update instance set built_in_icon = %s", (name,))
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "instance.icon",
        "instance",
        None,
        {"built_in_icon": {"from": before, "to": name}},
    )
    accent = branding.accent_after_picking(picked, ctx.instance["accent_color"])
    if accent != ctx.instance["accent_color"]:
        # The whole page is drawn again in the duck's accent.
        ctx.conn.execute("update instance set accent_color = %s", (accent,))
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "instance.branding",
            "instance",
            None,
            {"accent_color": {"from": ctx.instance["accent_color"], "to": accent}},
        )
        if ctx.request.headers.get("HX-Request"):
            return HTMLResponse("", headers={"HX-Refresh": "true"})
    return RedirectResponse("/admin/branding", status_code=303)


def _save_image(ctx: Ctx, kind: str, image: branding.Rendition) -> None:
    ctx.conn.execute(
        "insert into brand_images (kind, content_type, data, width, height) values (%s, %s, %s, %s, %s)"
        " on conflict (kind) do update set content_type = excluded.content_type, data = excluded.data,"
        " width = excluded.width, height = excluded.height, created_at = now()",
        (kind, image.content_type, image.data, image.width, image.height),
    )
    _set_image_version(ctx, kind, branding.image_version(image.data))


@router.post("/branding/{kind}/remove")
def remove_image(kind: str, ctx: Admin) -> Response:
    if kind not in IMAGE_CHECKS:
        raise NotFound()
    ctx.conn.execute("delete from brand_images where kind = %s", (kind,))
    _set_image_version(ctx, kind, None)
    return RedirectResponse("/admin/branding", status_code=303)


def _set_image_version(ctx: Ctx, kind: str, version: str | None) -> None:
    column = f"{kind}_version"
    before = ctx.instance[column]
    ctx.conn.execute(sql.SQL("update instance set {} = %s").format(sql.Identifier(column)), (version,))
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        f"instance.{kind}",
        "instance",
        None,
        {column: {"from": before, "to": version}},
    )


def _image_response(content_type: str, data: bytes, *, immutable: bool) -> Response:
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(data, media_type=content_type, headers=headers)


# People


def _users_page(
    ctx: Ctx,
    *,
    invite_link: str | None = None,
    invited: str | None = None,
    passkey_link: str | None = None,
    passkey_for: str | None = None,
    error: str | None = None,
    status: int = 200,
):
    users = ctx.conn.execute(
        "select u.id, u.email, u.display_name, u.role::text as role, u.photo_version, u.created_at, u.disabled_at,"
        " greatest(u.last_sign_in_at, (select max(last_used_at) from passkeys p where p.user_id = u.id))"
        " as last_sign_in"
        " from users u where u.kind = 'person' order by u.disabled_at nulls first, u.display_name"
    ).fetchall()
    pending = ctx.conn.execute(
        "select encode(token_hash, 'hex') as id, email, role::text as role, expires_at,"
        " email_status::text as email_status, email_error from invites"
        " where accepted_at is null and expires_at > now() order by created_at desc"
    ).fetchall()
    # Under passkeys, the people who had one but have none for this host, as after the instance moved to it.
    needing = (
        {p["id"]: p for p in hosts.needing_passkeys(ctx.conn, ctx.settings.rp_id)}
        if ctx.instance["sign_in_method"] == "passkeys"
        else {}
    )
    return ctx.render(
        "admin/users.html",
        users=users,
        needing=needing,
        host=ctx.settings.rp_id,
        passkey_link=passkey_link,
        passkey_for=passkey_for,
        invites=pending,
        can_email=invites.can_email(ctx.instance, ctx.settings),
        from_directory=directory.available(ctx.instance),
        roles=auth.ROLES,
        invite_link=invite_link,
        invited=invited,
        error=error,
        status_code=status,
    )


@router.get("/users")
def users_page(ctx: Admin) -> Response:
    return _users_page(ctx)


@router.get("/users/directory")
def search_directory(ctx: Admin, q: str = "") -> Response:
    """People at the identity provider who don't have an account here, for the invite form's suggestions."""
    if not directory.available(ctx.instance):
        raise NotFound()
    try:
        found = directory.search(ctx.conn, ctx.instance, ctx.settings.sign_in_key, q[:100])
    except directory.NotPermitted:
        return JSONResponse(
            {"people": [], "note": f"To suggest people, grant the app {directory.PERMISSION} in Entra ID."}
        )
    except OIDCError as e:
        return JSONResponse({"people": [], "note": str(e)})
    have = {
        r["email"]
        for r in ctx.conn.execute(
            "select email from users where email = any(%s)", ([p.email for p in found],)
        )
    }
    people = [{"name": p.name, "email": p.email} for p in found if p.email not in have]
    return JSONResponse({"people": people, "note": None if people else "No matches"})


@router.post("/users/invite")
def invite_user(email: Annotated[str, Form()], role: Annotated[str, Form()], ctx: Admin) -> Response:
    email = email.strip().lower()
    if not EMAIL.match(email) or role not in auth.ROLES:
        return _users_page(ctx, error="Enter an email address and choose a role.", status=422)
    if directory.available(ctx.instance):
        try:
            person = directory.find(ctx.conn, ctx.instance, ctx.settings.sign_in_key, email)
        except directory.NotPermitted:
            pass  # Nobody can be looked up until it's granted, so any address is taken.
        except OIDCError as e:
            return _users_page(ctx, error=f"Couldn't look up {email}. {e}", status=502)
        else:
            if person is None:
                return _users_page(ctx, error=f"{email} isn't in your organization's directory.", status=422)
            email = person.email
    if ctx.conn.execute("select 1 from users where email = %s", (email,)).fetchone():
        return _users_page(ctx, error=f"{email} already has an account.", status=422)
    assert ctx.user is not None
    token = auth.create_invite(ctx.conn, email, role, ctx.user["id"])
    audit.record(ctx.conn, ctx.user["id"], "invite.create", "invite", email, {"role": role})
    if invites.can_email(ctx.instance, ctx.settings):
        invites.queue_email(ctx.conn, ctx.settings, auth.token_hash(token), token)
    # Shown once: only the token's hash is kept.
    return _users_page(ctx, invite_link=f"{ctx.settings.base_url}/invite/{token}", invited=email)


@router.post("/users/{user_id}/passkey-link")
def passkey_link(user_id: int, ctx: Admin) -> Response:
    """A one-time link for someone with no passkey for this host to add one, emailed when Resend is set up."""
    person = next(
        (p for p in hosts.needing_passkeys(ctx.conn, ctx.settings.rp_id) if p["id"] == user_id), None
    )
    if person is None or ctx.instance["sign_in_method"] != "passkeys":
        raise NotFound()
    email = invites.can_email(ctx.instance, ctx.settings)
    link = hosts.issue_link(ctx.conn, ctx.settings, user_id, email=email)
    return _users_page(ctx, passkey_link=link, passkey_for=person["display_name"])


@router.post("/host-changes/{change_id}/dismiss")
def dismiss_host_change(change_id: int, ctx: Admin) -> Response:
    assert ctx.user is not None
    hosts.dismiss(ctx.conn, change_id, ctx.user["id"])
    back = urlsplit(ctx.request.headers.get("referer", "")).path
    return RedirectResponse(back if back.startswith("/admin/") else "/admin", status_code=303)


@router.post("/invites/{invite_id}/revoke")
def revoke_invite(invite_id: str, ctx: Admin) -> Response:
    try:
        key = bytes.fromhex(invite_id)
    except ValueError:
        raise NotFound() from None
    row = ctx.conn.execute(
        "delete from invites where token_hash = %s and accepted_at is null returning email", (key,)
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "invite.revoke", "invite", row["email"])
    return RedirectResponse("/admin/users", status_code=303)


def _other_active_admins(ctx: Ctx, user_id: int) -> int:
    row = ctx.conn.execute(
        "select count(*) as n from users where kind = 'person' and role = 'admin' and disabled_at is null"
        " and id <> %s",
        (user_id,),
    ).fetchone()
    return row["n"] if row else 0


def _target(ctx: Ctx, user_id: int) -> dict[str, Any]:
    # Lock admins while changing roles, so two admins can't demote each other at once.
    ctx.conn.execute("select id from users where role = 'admin' for update")
    user = ctx.conn.execute(
        "select id, email, role::text as role, disabled_at from users where id = %s and kind = 'person'",
        (user_id,),
    ).fetchone()
    if user is None:
        raise NotFound()
    return user


@router.post("/users/{user_id}/role")
def change_role(user_id: int, role: Annotated[str, Form()], ctx: Admin) -> Response:
    target = _target(ctx, user_id)
    assert ctx.user is not None
    # Nobody changes their own role: another admin has to, so an admin can't demote themselves by mistake.
    if user_id == ctx.user["id"]:
        return _users_page(ctx, error="Another admin has to change your role.", status=422)
    if role not in auth.ROLES:
        return _users_page(ctx, error="Choose a role.", status=422)
    if target["role"] == "admin" and role != "admin" and _other_active_admins(ctx, user_id) == 0:
        return _users_page(ctx, error="The instance needs at least one admin.", status=422)
    if role != target["role"]:
        ctx.conn.execute("update users set role = %s where id = %s", (role, user_id))
        audit.record(
            ctx.conn, ctx.user["id"], "user.role", "user", user_id, {"from": target["role"], "to": role}
        )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/disable")
def disable_user(user_id: int, ctx: Admin) -> Response:
    target = _target(ctx, user_id)
    assert ctx.user is not None
    if user_id == ctx.user["id"]:
        return _users_page(ctx, error="You can't disable your own account.", status=422)
    if target["role"] == "admin" and _other_active_admins(ctx, user_id) == 0:
        return _users_page(ctx, error="The instance needs at least one admin.", status=422)
    ctx.conn.execute("update users set disabled_at = now() where id = %s and disabled_at is null", (user_id,))
    ctx.conn.execute("delete from sessions where user_id = %s", (user_id,))
    audit.record(ctx.conn, ctx.user["id"], "user.disable", "user", user_id)
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/enable")
def enable_user(user_id: int, ctx: Admin) -> Response:
    _target(ctx, user_id)
    ctx.conn.execute("update users set disabled_at = null where id = %s", (user_id,))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "user.enable", "user", user_id)
    return RedirectResponse("/admin/users", status_code=303)


# Service accounts: for apps and automation, which use the API through their tokens and never sign in.


def _service_accounts_page(
    ctx: Ctx,
    *,
    values: dict | None = None,
    errors: dict | None = None,
    rate_value: str | None = None,
    rate_error: str | None = None,
    status: int = 200,
) -> Response:
    return ctx.render(
        "admin/service_accounts.html",
        accounts=service_accounts.list_all(ctx.conn),
        roles=auth.ROLES,
        values=values or {"role": "viewer"},
        errors=errors or {},
        rate_value=rate_value,
        rate_error=rate_error,
        rate_max=RATE_LIMIT_MAX,
        status_code=status,
    )


@router.get("/service-accounts")
def service_accounts_page(ctx: Admin) -> Response:
    return _service_accounts_page(ctx)


@router.post("/service-accounts")
async def create_service_account(ctx: Admin) -> Response:
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = service_accounts.validate(form)
    assert ctx.user is not None
    account = None if errs else service_accounts.create(ctx.conn, ctx.user["id"], values)
    if account is None and not errs:
        errs["name"] = "Another service account has this name."
    if errs:
        return _service_accounts_page(ctx, values=values, errors=errs, status=422)
    assert account is not None
    return RedirectResponse(f"/admin/service-accounts/{account['id']}", status_code=303)


# Before the routes by account, which would take its name for an id.
@router.post("/service-accounts/rate-limit")
async def save_rate_limit(ctx: Admin) -> Response:
    """How many calls a minute every token may make, a person's or a service account's."""
    raw = str((await ctx.request.form()).get("api_rate_limit") or "").strip()
    limit = int(raw) if raw.isdigit() else 0
    if not 1 <= limit <= RATE_LIMIT_MAX:
        return _service_accounts_page(
            ctx, rate_value=raw, rate_error=f"A whole number from 1 to {RATE_LIMIT_MAX:,}.", status=422
        )
    old = ctx.instance["api_rate_limit"]
    if limit != old:
        ctx.conn.execute("update instance set api_rate_limit = %s", (limit,))
        assert ctx.user is not None
        audit.record(
            ctx.conn, ctx.user["id"], "instance.api_rate_limit", "instance", None, {"from": old, "to": limit}
        )
    return RedirectResponse("/admin/service-accounts#rate-limit", status_code=303)


def _service_account(ctx: Ctx, account_id: int) -> dict[str, Any]:
    account = service_accounts.get(ctx.conn, account_id)
    if account is None:
        raise NotFound()
    return account


def _service_account_page(
    ctx: Ctx,
    account: dict[str, Any],
    *,
    values: dict | None = None,
    errors: dict | None = None,
    token_form: dict | None = None,
    token_errors: dict | None = None,
    new_token: dict | None = None,
    token_edit: dict | None = None,
    status: int = 200,
) -> Response:
    return ctx.render(
        "admin/service_account.html",
        settings_section="/admin/service-accounts",
        account=account,
        roles=auth.ROLES,
        values=values or account,
        errors=errors or {},
        api_tokens=tokens.for_user(ctx.conn, account["id"]),
        token_scopes=tokens.scopes_for(account["role"]),
        token_expiry=tokens.EXPIRY_DAYS,
        token_form=token_form or tokens.blank_form(account["role"]),
        token_errors=token_errors or {},
        new_token=new_token,
        token_edit=token_edit or {},
        status_code=status,
    )


@router.get("/service-accounts/{account_id}")
def service_account_page(account_id: int, ctx: Admin) -> Response:
    return _service_account_page(ctx, _service_account(ctx, account_id))


@router.post("/service-accounts/{account_id}")
async def update_service_account(account_id: int, ctx: Admin) -> Response:
    account = _service_account(ctx, account_id)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = service_accounts.validate(form)
    assert ctx.user is not None
    if not errs and not service_accounts.update(ctx.conn, ctx.user["id"], account, values):
        errs["name"] = "Another service account has this name."
    if errs:
        return _service_account_page(ctx, account, values=values, errors=errs, status=422)
    return RedirectResponse(f"/admin/service-accounts/{account_id}", status_code=303)


@router.post("/service-accounts/{account_id}/disable")
def disable_service_account(account_id: int, ctx: Admin) -> Response:
    assert ctx.user is not None
    service_accounts.set_disabled(ctx.conn, ctx.user["id"], _service_account(ctx, account_id), True)
    return RedirectResponse(f"/admin/service-accounts/{account_id}", status_code=303)


@router.post("/service-accounts/{account_id}/enable")
def enable_service_account(account_id: int, ctx: Admin) -> Response:
    assert ctx.user is not None
    service_accounts.set_disabled(ctx.conn, ctx.user["id"], _service_account(ctx, account_id), False)
    return RedirectResponse(f"/admin/service-accounts/{account_id}", status_code=303)


@router.post("/service-accounts/{account_id}/tokens")
async def create_service_account_token(account_id: int, ctx: Admin) -> Response:
    account = _service_account(ctx, account_id)
    data = await ctx.request.form()
    values, errs = tokens.validate(
        {k: str(v) for k, v in data.items()},
        account["role"],
        [str(v) for v in data.getlist("projects")],
        {p["id"] for p in ctx.projects},
    )
    if errs:
        return _service_account_page(ctx, account, token_form=values, token_errors=errs, status=422)
    assert ctx.user is not None
    row, secret = tokens.create(
        ctx.conn,
        account["id"],
        values["label"],
        values["control_scope"],
        int(values["expires"]) if values["expires"] else None,
        values["projects"] or None,
        query=values["query"],
        actor_id=ctx.user["id"],
    )
    # Rendered rather than redirected, so the token is never in a URL or a later page.
    return _service_account_page(ctx, account, new_token={"secret": secret, **row})


@router.post("/service-accounts/{account_id}/tokens/{token_id}")
async def update_service_account_token(account_id: int, token_id: int, ctx: Admin) -> Response:
    account = _service_account(ctx, account_id)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    if not tokens.editable(ctx.conn, account["id"], token_id):
        raise NotFound()
    values, errs = tokens.validate(form, account["role"])
    if errs:
        return _service_account_page(
            ctx, account, token_edit={"id": token_id, "form": values, "errors": errs}, status=422
        )
    assert ctx.user is not None
    if not tokens.update(
        ctx.conn,
        account["id"],
        token_id,
        values["label"],
        values["control_scope"],
        values["query"],
        actor_id=ctx.user["id"],
    ):
        raise NotFound()
    return RedirectResponse(f"/admin/service-accounts/{account_id}#api-tokens", status_code=303)


@router.post("/service-accounts/{account_id}/tokens/{token_id}/revoke")
def revoke_service_account_token(account_id: int, token_id: int, ctx: Admin) -> Response:
    account = _service_account(ctx, account_id)
    assert ctx.user is not None
    if tokens.revoke(ctx.conn, account["id"], token_id, actor_id=ctx.user["id"]) is None:
        raise NotFound()
    return RedirectResponse(f"/admin/service-accounts/{account_id}#api-tokens", status_code=303)


# Audit log


@router.get("/audit")
def audit_page(ctx: Admin, before: int | None = None) -> Response:
    entries = ctx.conn.execute(
        "select a.id, a.at, a.action, a.target_type, a.target_id, a.detail, u.display_name as actor"
        " from audit_log a left join users u on u.id = a.actor_id"
        " where %(before)s::bigint is null or a.id < %(before)s"
        " order by a.id desc limit 100",
        {"before": before},
    ).fetchall()
    older = entries[-1]["id"] if len(entries) == 100 else None
    return ctx.render("admin/audit.html", entries=entries, older=older)


# Served to everyone: browsers ask for the icons, and sites for the OpenGraph Image, without signing in.

public = APIRouter()


@public.get("/brand/{name}")
def brand_image(name: str, ctx: Public, v: str = "") -> Response:
    kind = "icon" if name in branding.ICON_FILES else "og_image" if name == "og-image.jpg" else None
    if kind is None:
        raise NotFound()
    images = {
        row["kind"]: row
        for row in ctx.conn.execute(
            "select kind, content_type, data from brand_images where kind in ('icon', %s)", (kind,)
        ).fetchall()
    }
    built_in = branding.built_in_icon(ctx.instance)
    icon = built_in.data if built_in else bytes(images["icon"]["data"])
    if kind == "icon":
        content_type, data = branding.icon_file(icon, name)
    elif kind in images:
        content_type, data = images[kind]["content_type"], bytes(images[kind]["data"])
    else:
        content_type = "image/jpeg"
        data = branding.default_og_image(icon, ctx.instance["name"], ctx.instance["accent_color"])
    return _image_response(content_type, data, immutable=bool(v))


@public.get("/favicon.ico", include_in_schema=False)
def root_favicon(ctx: Public) -> Response:
    return brand_image("favicon.ico", ctx)


@public.get("/apple-touch-icon.png", include_in_schema=False)
def root_touch_icon(ctx: Public) -> Response:
    return brand_image("apple-touch-icon.png", ctx)
