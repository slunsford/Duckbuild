"""Instance administration: branding, people and the audit log."""

import hashlib
import re
from typing import Annotated, Any

from fastapi import APIRouter, Form, UploadFile
from fastapi.responses import RedirectResponse, Response

from duck_wrangler import audit, auth, branding
from duck_wrangler.web.context import Admin, Ctx, NotFound, Public

router = APIRouter(prefix="/admin")

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
ASSET_URL = re.compile(r"^(https://[^\s\"'<>]+|/[^\s\"'<>/][^\s\"'<>]*)$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# Branding


def _branding_page(ctx: Ctx, *, values=None, errors=None, upload_errors=None, status: int = 200) -> Response:
    pending = {
        row["kind"]: row
        for row in ctx.conn.execute(
            "select kind, content_type, width, height, filename, length(data) as bytes, created_at"
            " from brand_images where state = 'pending'"
        ).fetchall()
    }
    return ctx.render(
        "admin/branding.html",
        values=values or ctx.instance,
        errors=errors or {},
        pending=pending,
        checks={kind: _check(ctx, kind) for kind in pending},
        upload_errors=upload_errors or {},
        status_code=status,
    )


def _check(ctx: Ctx, kind: str) -> branding.Checked:
    """Re-run the checks on a pending upload so the review shows its warnings and facts."""
    row = ctx.conn.execute(
        "select data from brand_images where kind = %s and state = 'pending'", (kind,)
    ).fetchone()
    assert row is not None
    return (branding.check_logo if kind == "logo" else branding.check_favicon)(bytes(row["data"]))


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
        return Response("A hex color such as #3b6fd8.", status_code=422)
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
    return Response("Saved.", media_type="text/plain")


# Branding images: an upload is checked and held as pending until an admin reviews it and applies it.

IMAGE_KINDS = {"logo": "logo_url", "favicon": "favicon_url"}
# The sizes served for each kind, and where the instance row points to them.
ACTIVE_KINDS = {"logo": ["logo"], "favicon": ["favicon", "favicon_png", "favicon_ico", "touch_icon"]}


@router.post("/branding/{kind}/upload")
async def upload_image(kind: str, file: UploadFile, ctx: Admin) -> Response:
    if kind not in IMAGE_KINDS:
        raise NotFound()
    data = await file.read(branding.MAX_UPLOAD_BYTES + 1)
    result = (branding.check_logo if kind == "logo" else branding.check_favicon)(data)
    if not result.ok:
        return _branding_page(ctx, upload_errors={kind: result.errors}, status=422)
    ctx.conn.execute("delete from brand_images where state = 'pending' and kind = %s", (kind,))
    # The original upload (re-encoded) is what's held; applying it derives the rest again.
    main = next(r for r in result.renditions if r.kind == kind)
    ctx.conn.execute(
        "insert into brand_images (kind, state, content_type, data, width, height, filename)"
        " values (%s, 'pending', %s, %s, %s, %s, %s)",
        (kind, main.content_type, main.data, main.width, main.height, (file.filename or "")[:200]),
    )
    return RedirectResponse(f"/admin/branding#{kind}", status_code=303)


@router.get("/branding/{kind}/pending")
def pending_image(kind: str, ctx: Admin, size: str = "") -> Response:
    if kind not in IMAGE_KINDS:
        raise NotFound()
    row = ctx.conn.execute(
        "select content_type, data from brand_images where kind = %s and state = 'pending'", (kind,)
    ).fetchone()
    if row is None:
        raise NotFound()
    content_type, data = row["content_type"], bytes(row["data"])
    if kind == "favicon" and size in {"favicon_png", "touch_icon"}:
        derived = next(r for r in branding.check_favicon(data).renditions if r.kind == size)
        content_type, data = derived.content_type, derived.data
    return _image_response(content_type, data, immutable=False)


@router.post("/branding/{kind}/apply")
def apply_image(kind: str, ctx: Admin) -> Response:
    if kind not in IMAGE_KINDS:
        raise NotFound()
    row = ctx.conn.execute(
        "select data from brand_images where kind = %s and state = 'pending'", (kind,)
    ).fetchone()
    if row is None:
        return RedirectResponse("/admin/branding", status_code=303)
    data = bytes(row["data"])
    result = branding.check_logo(data) if kind == "logo" else branding.check_favicon(data)
    if not result.ok:
        return _branding_page(ctx, upload_errors={kind: result.errors}, status=422)
    ctx.conn.execute(
        "delete from brand_images where state = 'active' and kind = any(%s)", (ACTIVE_KINDS[kind],)
    )
    for r in result.renditions:
        ctx.conn.execute(
            "insert into brand_images (kind, state, content_type, data, width, height)"
            " values (%s, 'active', %s, %s, %s, %s)",
            (r.kind, r.content_type, r.data, r.width, r.height),
        )
    ctx.conn.execute("delete from brand_images where state = 'pending' and kind = %s", (kind,))
    version = hashlib.sha256(data).hexdigest()[:10]
    url = f"/brand/{'logo' if kind == 'logo' else 'favicon.png'}?v={version}"
    _set_image_url(ctx, kind, url)
    return RedirectResponse("/admin/branding", status_code=303)


@router.post("/branding/{kind}/discard")
def discard_image(kind: str, ctx: Admin) -> Response:
    if kind not in IMAGE_KINDS:
        raise NotFound()
    ctx.conn.execute("delete from brand_images where state = 'pending' and kind = %s", (kind,))
    return RedirectResponse("/admin/branding", status_code=303)


@router.post("/branding/{kind}/remove")
def remove_image(kind: str, ctx: Admin) -> Response:
    if kind not in IMAGE_KINDS:
        raise NotFound()
    ctx.conn.execute("delete from brand_images where kind = any(%s)", (ACTIVE_KINDS[kind],))
    _set_image_url(ctx, kind, None)
    return RedirectResponse("/admin/branding", status_code=303)


def _set_image_url(ctx: Ctx, kind: str, url: str | None) -> None:
    column = IMAGE_KINDS[kind]
    before = ctx.instance[column]
    ctx.conn.execute(f"update instance set {column} = %s", (url,))
    assert ctx.user is not None
    audit.record(
        ctx.conn, ctx.user["id"], f"instance.{kind}", "instance", None, {column: {"from": before, "to": url}}
    )


def _image_response(content_type: str, data: bytes, *, immutable: bool) -> Response:
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable" if immutable else "no-store",
        "X-Content-Type-Options": "nosniff",
        # An SVG opened directly can't run script or load anything.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    }
    return Response(data, media_type=content_type, headers=headers)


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


# Served to everyone: the sign-in page shows the logo and the browser asks for the icons before signing in.

public = APIRouter()
SERVED = {
    "logo": "logo",
    "favicon.png": "favicon_png",
    "favicon.ico": "favicon_ico",
    "apple-touch-icon.png": "touch_icon",
}


@public.get("/brand/{name}")
def brand_image(name: str, ctx: Public, v: str = "") -> Response:
    kind = SERVED.get(name)
    row = (
        ctx.conn.execute(
            "select content_type, data from brand_images where kind = %s and state = 'active'", (kind,)
        ).fetchone()
        if kind
        else None
    )
    if row is None:
        raise NotFound()
    return _image_response(row["content_type"], bytes(row["data"]), immutable=bool(v))


@public.get("/favicon.ico", include_in_schema=False)
def root_favicon(ctx: Public) -> Response:
    return brand_image("favicon.ico", ctx)


@public.get("/apple-touch-icon.png", include_in_schema=False)
def root_touch_icon(ctx: Public) -> Response:
    return brand_image("apple-touch-icon.png", ctx)
