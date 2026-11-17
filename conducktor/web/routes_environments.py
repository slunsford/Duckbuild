"""Environments: what each one builds, from which ref, as which service account."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response
from psycopg import errors

from conducktor import audit, sealing
from conducktor.db import Conn
from conducktor.web.context import Admin, Ctx, NotFound, Operator, Viewer
from conducktor.web.routes_alerts import recipients_for

router = APIRouter(prefix="/environments")

REF_KINDS = {
    "release": "Latest release",
    "prerelease": "Latest release or prerelease",
    "branch": "Branch",
    "tag": "Tag",
}
FIELDS = (
    "slug",
    "name",
    "service_account",
    "ref_kind",
    "ref_name",
    "target_database",
    "dbt_target",
    "dbt_schema",
    "dbt_version",
)

SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
TARGET = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
GIT_REF = re.compile(r"^(?!.*\.\.)(?!/)[A-Za-z0-9._/-]{1,200}(?<!/)$")
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")
ALIAS = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
ATTACH_SOURCE = re.compile(r"^md:(_share/[A-Za-z0-9_]+/[0-9a-f-]{36}|[A-Za-z_][A-Za-z0-9_]{0,62})$")


def validate(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {k: (form.get(k) or "").strip() for k in FIELDS}
    errs: dict[str, str] = {}
    if not SLUG.match(values["slug"]):
        errs["slug"] = "Lowercase letters, digits, - and _, starting with a letter."
    if not values["name"]:
        errs["name"] = "Required."
    if not values["service_account"]:
        errs["service_account"] = "Required."
    if values["ref_kind"] not in REF_KINDS:
        errs["ref_kind"] = "Choose what this environment follows."
    if values["ref_kind"] in ("branch", "tag"):
        if not GIT_REF.match(values["ref_name"]):
            errs["ref_name"] = "Enter a branch or tag name."
    else:
        values["ref_name"] = None
    if not IDENTIFIER.match(values["target_database"]):
        errs["target_database"] = "A database name: letters, digits and _."
    if not TARGET.match(values["dbt_target"]):
        errs["dbt_target"] = "Lowercase letters, digits, - and _."
    if not values["dbt_schema"]:
        values["dbt_schema"] = None
    elif not IDENTIFIER.match(values["dbt_schema"]):
        errs["dbt_schema"] = "A schema name: letters, digits and _, or leave it empty."
    if not values["dbt_version"]:
        values["dbt_version"] = None
    elif not VERSION.match(values["dbt_version"]):
        errs["dbt_version"] = "A version such as 2.0.11, or leave it empty."
    return values, errs


def _load(conn: Conn, slug: str) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, s.hint as token_hint, s.created_at as token_set_at"
        " from environments e left join secrets s on s.id = e.token_secret_id where e.slug = %s",
        (slug,),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


def _attachments(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select id, alias, source from environment_attachments where environment_id = %s order by alias",
        (env_id,),
    ).fetchall()


def _store_token(ctx: Ctx, env: dict[str, Any], token: str) -> str | None:
    """Seal a token and point the environment at it. Returns an error message, or None."""
    token = token.strip()
    if not token:
        return None
    if not ctx.settings.secrets_public_key:
        return "Tokens can't be saved: CONDUCKTOR_SECRETS_PUBLIC_KEY isn't set on the web service."
    assert ctx.user is not None
    secret = ctx.conn.execute(
        "insert into secrets (purpose, sealed, hint, created_by) values (%s, %s, %s, %s) returning id",
        (
            f"motherduck_token:{env['slug']}",
            sealing.seal(ctx.settings.secrets_public_key, token),
            sealing.hint(token),
            ctx.user["id"],
        ),
    ).fetchone()
    assert secret is not None
    ctx.conn.execute(
        "update environments set token_secret_id = %s, updated_at = now() where id = %s",
        (secret["id"], env["id"]),
    )
    if env.get("token_secret_id"):
        ctx.conn.execute("delete from secrets where id = %s", (env["token_secret_id"],))
    audit.record(ctx.conn, ctx.user["id"], "environment.token.set", "environment", env["slug"])
    return None


@router.get("")
def list_environments(ctx: Viewer) -> Response:
    envs = ctx.conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, e.token_secret_id is not null as has_token"
        " from environments e order by e.name"
    ).fetchall()
    return ctx.render("environments/list.html", environments=envs, ref_kinds=REF_KINDS)


@router.get("/new")
def new_environment(ctx: Admin) -> Response:
    defaults = {"ref_kind": "branch", "ref_name": "main"}
    return ctx.render("environments/form.html", env=None, values=defaults, errors={}, ref_kinds=REF_KINDS)


@router.post("")
async def create_environment(ctx: Admin) -> Response:
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = validate(form)
    if not errs:
        try:
            with ctx.conn.transaction():
                env = ctx.conn.execute(
                    f"insert into environments ({', '.join(FIELDS)})"
                    f" values ({', '.join(['%s'] * len(FIELDS))}) returning *",
                    [values[k] for k in FIELDS],
                ).fetchone()
        except errors.UniqueViolation:
            errs["slug"] = "Another environment uses this slug."
    if errs:
        return ctx.render(
            "environments/form.html",
            env=None,
            values=values,
            errors=errs,
            ref_kinds=REF_KINDS,
            status_code=422,
        )
    assert env is not None and ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.create", "environment", env["slug"], values)
    if token_error := _store_token(ctx, env, form.get("token", "")):
        # The environment is saved; show it with the token error so the token can be set again.
        return ctx.render(
            "environments/detail.html",
            env=_load(ctx.conn, env["slug"]),
            attachments=[],
            ref_kinds=REF_KINDS,
            token_error=token_error,
            status_code=422,
        )
    return RedirectResponse(f"/environments/{env['slug']}", status_code=303)


@router.get("/{slug}")
def show_environment(slug: str, ctx: Viewer) -> Response:
    env = _load(ctx.conn, slug)
    jobs = ctx.conn.execute(
        "select j.*, d.name as defer_name,"
        " (select status::text from runs r where r.job_id = j.id order by r.id desc limit 1) as last_status"
        " from jobs j left join environments d on d.id = j.defer_environment_id"
        " where j.environment_id = %s order by j.name",
        (env["id"],),
    ).fetchall()
    recent = ctx.conn.execute(
        "select r.id, r.status::text as status, r.queued_at, r.git_sha,"
        " (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id and s.position = 1)"
        " as first_step,"
        " j.name as job_name from runs r left join jobs j on j.id = r.job_id"
        " where r.environment_id = %s order by r.id desc limit 10",
        (env["id"],),
    ).fetchall()
    return ctx.render(
        "environments/detail.html",
        env=env,
        attachments=_attachments(ctx.conn, env["id"]),
        ref_kinds=REF_KINDS,
        jobs=jobs,
        recent_runs=recent,
        recipients=recipients_for(ctx.conn, environment_id=env["id"]),
    )


@router.get("/{slug}/edit")
def edit_environment(slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, slug)
    return ctx.render(
        "environments/form.html", env=env, tab="environment", values=env, errors={}, ref_kinds=REF_KINDS
    )


@router.get("/{slug}/edit/token")
def edit_token(slug: str, ctx: Admin) -> Response:
    return ctx.render("environments/token.html", env=_load(ctx.conn, slug), tab="token")


@router.get("/{slug}/edit/databases")
def edit_databases(slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, slug)
    return ctx.render(
        "environments/databases.html", env=env, tab="databases", attachments=_attachments(ctx.conn, env["id"])
    )


@router.get("/{slug}/edit/alerts")
def edit_alerts(slug: str, ctx: Operator) -> Response:
    env = _load(ctx.conn, slug)
    return ctx.render(
        "environments/alerts.html",
        env=env,
        tab="alerts",
        recipients=recipients_for(ctx.conn, environment_id=env["id"]),
        recipients_url=f"/environments/{slug}/recipients",
    )


@router.post("/{slug}")
async def update_environment(slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, slug)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = validate(form)
    if not errs:
        try:
            with ctx.conn.transaction():
                ctx.conn.execute(
                    f"update environments set {', '.join(f'{k} = %s' for k in FIELDS)}, updated_at = now()"
                    " where id = %s",
                    [*(values[k] for k in FIELDS), env["id"]],
                )
        except errors.UniqueViolation:
            errs["slug"] = "Another environment uses this slug."
    if errs:
        return ctx.render(
            "environments/form.html",
            env=env,
            tab="environment",
            values=values,
            errors=errs,
            ref_kinds=REF_KINDS,
            status_code=422,
        )
    assert ctx.user is not None
    changed = {k: {"from": env[k], "to": values[k]} for k in FIELDS if env[k] != values[k]}
    if changed:
        audit.record(ctx.conn, ctx.user["id"], "environment.update", "environment", values["slug"], changed)
    return RedirectResponse(f"/environments/{values['slug']}", status_code=303)


@router.post("/{slug}/token")
def set_token(slug: str, token: Annotated[str, Form()], ctx: Admin) -> Response:
    env = _load(ctx.conn, slug)
    token_error = _store_token(ctx, env, token) if token.strip() else "Paste the service account's token."
    if token_error:
        return ctx.render(
            "environments/token.html", env=env, tab="token", token_error=token_error, status_code=422
        )
    return RedirectResponse(f"/environments/{slug}/edit/token", status_code=303)


@router.post("/{slug}/delete")
def delete_environment(slug: str, ctx: Admin, confirm: Annotated[str, Form()] = "") -> Response:
    env = _load(ctx.conn, slug)
    if confirm != slug:
        return RedirectResponse(f"/environments/{slug}/edit", status_code=303)
    assert ctx.user is not None
    # Removes Conducktor's record only. Databases and shares in MotherDuck are left alone.
    ctx.conn.execute("delete from environments where id = %s", (env["id"],))
    if env["token_secret_id"]:
        ctx.conn.execute("delete from secrets where id = %s", (env["token_secret_id"],))
    audit.record(ctx.conn, ctx.user["id"], "environment.delete", "environment", slug)
    return RedirectResponse("/environments", status_code=303)


# Attachments: returned as a partial so htmx can swap the list in place.


def _attachments_partial(ctx: Ctx, env: dict[str, Any], error: str | None = None, form=None) -> Response:
    return ctx.render(
        "environments/_attachments.html",
        env=env,
        attachments=_attachments(ctx.conn, env["id"]),
        error=error,
        form=form or {},
        status_code=422 if error else 200,
    )


@router.post("/{slug}/attachments")
def add_attachment(
    slug: str,
    alias: Annotated[str, Form()],
    source: Annotated[str, Form()],
    ctx: Admin,
) -> Response:
    env = _load(ctx.conn, slug)
    alias, source = alias.strip(), source.strip()
    form = {"alias": alias, "source": source}
    if not ALIAS.match(alias):
        return _attachments_partial(ctx, env, "Aliases are lowercase letters, digits and _.", form)
    if not ATTACH_SOURCE.match(source):
        return _attachments_partial(
            ctx, env, "Use md:<database> or a share URL, md:_share/<name>/<id>.", form
        )
    try:
        with ctx.conn.transaction():
            ctx.conn.execute(
                "insert into environment_attachments (environment_id, alias, source) values (%s, %s, %s)",
                (env["id"], alias, source),
            )
    except errors.UniqueViolation:
        return _attachments_partial(ctx, env, f"The alias {alias} is already in use.", form)
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.attach", "environment", slug, form)
    return _attachments_partial(ctx, env)


@router.post("/{slug}/attachments/{attachment_id}/delete")
def remove_attachment(slug: str, attachment_id: int, ctx: Admin) -> Response:
    env = _load(ctx.conn, slug)
    row = ctx.conn.execute(
        "delete from environment_attachments where id = %s and environment_id = %s returning alias, source",
        (attachment_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.detach", "environment", slug, row)
    return _attachments_partial(ctx, env)
