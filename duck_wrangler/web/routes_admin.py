"""Instance administration: branding, people and the audit log."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response

from duck_wrangler import audit, auth
from duck_wrangler.web.context import Admin, Ctx, NotFound

router = APIRouter(prefix="/admin")

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
ASSET_URL = re.compile(r"^(https://[^\s\"'<>]+|/[^\s\"'<>/][^\s\"'<>]*)$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
BRANDING = ("name", "accent_color", "logo_url", "favicon_url", "sender_address")


# Branding


@router.get("/branding")
def branding_page(ctx: Admin) -> Response:
    return ctx.render("admin/branding.html", values=ctx.instance, errors={})


@router.post("/branding")
async def save_branding(ctx: Admin) -> Response:
    form = await ctx.request.form()
    values: dict[str, Any] = {k: str(form.get(k) or "").strip() for k in BRANDING}
    errs = {}
    if not 1 <= len(values["name"]) <= 60:
        errs["name"] = "Between 1 and 60 characters."
    if not HEX_COLOR.match(values["accent_color"]):
        errs["accent_color"] = "A hex color such as #3b6fd8."
    for key in ("logo_url", "favicon_url"):
        if values[key] and not ASSET_URL.match(values[key]):
            errs[key] = "An https:// URL or a path on this site."
    if values["sender_address"] and not EMAIL.match(values["sender_address"]):
        errs["sender_address"] = "An email address."
    if errs:
        return ctx.render("admin/branding.html", values=values, errors=errs, status_code=422)
    for key in ("logo_url", "favicon_url", "sender_address"):
        values[key] = values[key] or None
    changed = {
        k: {"from": ctx.instance[k], "to": values[k]} for k in BRANDING if ctx.instance[k] != values[k]
    }
    if changed:
        ctx.conn.execute(
            "update instance set name = %s, accent_color = %s, logo_url = %s, favicon_url = %s,"
            " sender_address = %s",
            [values[k] for k in BRANDING],
        )
        assert ctx.user is not None
        audit.record(ctx.conn, ctx.user["id"], "instance.branding", "instance", None, changed)
    return RedirectResponse("/admin/branding?saved=1", status_code=303)


# People


def _users_page(ctx: Ctx, *, invite_link: str | None = None, error: str | None = None, status: int = 200):
    users = ctx.conn.execute(
        "select u.id, u.email, u.display_name, u.role::text as role, u.created_at, u.disabled_at,"
        " (select max(last_used_at) from passkeys p where p.user_id = u.id) as last_sign_in"
        " from users u order by u.disabled_at nulls first, u.display_name"
    ).fetchall()
    invites = ctx.conn.execute(
        "select encode(token_hash, 'hex') as id, email, role::text as role, expires_at from invites"
        " where accepted_at is null and expires_at > now() order by created_at desc"
    ).fetchall()
    return ctx.render(
        "admin/users.html",
        users=users,
        invites=invites,
        roles=auth.ROLES,
        invite_link=invite_link,
        error=error,
        status_code=status,
    )


@router.get("/users")
def users_page(ctx: Admin) -> Response:
    return _users_page(ctx)


@router.post("/users/invite")
def invite_user(email: Annotated[str, Form()], role: Annotated[str, Form()], ctx: Admin) -> Response:
    email = email.strip().lower()
    if not EMAIL.match(email) or role not in auth.ROLES:
        return _users_page(ctx, error="Enter an email address and choose a role.", status=422)
    if ctx.conn.execute("select 1 from users where email = %s", (email,)).fetchone():
        return _users_page(ctx, error=f"{email} already has an account.", status=422)
    assert ctx.user is not None
    token = auth.create_invite(ctx.conn, email, role, ctx.user["id"])
    audit.record(ctx.conn, ctx.user["id"], "invite.create", "invite", email, {"role": role})
    # Shown once: only the token's hash is stored.
    return _users_page(ctx, invite_link=f"{ctx.settings.base_url}/invite/{token}")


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
        "select count(*) as n from users where role = 'admin' and disabled_at is null and id <> %s",
        (user_id,),
    ).fetchone()
    return row["n"] if row else 0


def _target(ctx: Ctx, user_id: int) -> dict[str, Any]:
    # Lock admins while changing roles, so two admins can't demote each other at once.
    ctx.conn.execute("select id from users where role = 'admin' for update")
    user = ctx.conn.execute(
        "select id, email, role::text as role, disabled_at from users where id = %s", (user_id,)
    ).fetchone()
    if user is None:
        raise NotFound()
    return user


@router.post("/users/{user_id}/role")
def change_role(user_id: int, role: Annotated[str, Form()], ctx: Admin) -> Response:
    target = _target(ctx, user_id)
    if role not in auth.ROLES:
        return _users_page(ctx, error="Choose a role.", status=422)
    if target["role"] == "admin" and role != "admin" and _other_active_admins(ctx, user_id) == 0:
        return _users_page(ctx, error="The instance needs at least one admin.", status=422)
    if role != target["role"]:
        ctx.conn.execute("update users set role = %s where id = %s", (role, user_id))
        assert ctx.user is not None
        audit.record(
            ctx.conn, ctx.user["id"], "user.role", "user", user_id, {"from": target["role"], "to": role}
        )
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/disable")
def disable_user(user_id: int, ctx: Admin) -> Response:
    target = _target(ctx, user_id)
    if target["role"] == "admin" and _other_active_admins(ctx, user_id) == 0:
        return _users_page(ctx, error="The instance needs at least one admin.", status=422)
    ctx.conn.execute("update users set disabled_at = now() where id = %s and disabled_at is null", (user_id,))
    ctx.conn.execute("delete from sessions where user_id = %s", (user_id,))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "user.disable", "user", user_id)
    return RedirectResponse("/admin/users", status_code=303)


@router.post("/users/{user_id}/enable")
def enable_user(user_id: int, ctx: Admin) -> Response:
    _target(ctx, user_id)
    ctx.conn.execute("update users set disabled_at = null where id = %s", (user_id,))
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "user.enable", "user", user_id)
    return RedirectResponse("/admin/users", status_code=303)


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


# Repository

REPO_URL = re.compile(r"^(https://[^\s]+|ssh://[^\s]+|git@[\w.-]+:[^\s]+|file:///[^\s]+)$")
PROJECT_DIR = re.compile(r"^(\.|(?!/)(?!.*(^|/)\.\.(/|$))[\w./-]{1,200})$")


@router.get("/repository")
def repository_page(ctx: Admin) -> Response:
    return ctx.render("admin/repository.html", values=ctx.instance, errors={})


@router.post("/repository")
def save_repository(
    ctx: Admin, repo_url: Annotated[str, Form()], dbt_project_dir: Annotated[str, Form()] = "."
) -> Response:
    values = {"repo_url": repo_url.strip(), "dbt_project_dir": dbt_project_dir.strip().strip("/") or "."}
    errs = {}
    if not REPO_URL.match(values["repo_url"]):
        errs["repo_url"] = "An https://, ssh:// or git@ URL."
    if not PROJECT_DIR.match(values["dbt_project_dir"]):
        errs["dbt_project_dir"] = "A path inside the repository, such as . or transform."
    if errs:
        return ctx.render("admin/repository.html", values=values, errors=errs, status_code=422)
    changed = {k: {"from": ctx.instance[k], "to": v} for k, v in values.items() if ctx.instance[k] != v}
    if changed:
        ctx.conn.execute(
            "update instance set repo_url = %s, dbt_project_dir = %s",
            (values["repo_url"], values["dbt_project_dir"]),
        )
        assert ctx.user is not None
        audit.record(ctx.conn, ctx.user["id"], "instance.repository", "instance", None, changed)
    return RedirectResponse("/admin/repository?saved=1", status_code=303)
