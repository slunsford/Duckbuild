"""Projects and connections in settings, and the nav's project picker."""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response
from psycopg import errors

from duckbuild import audit, checks, connections, github, history, operations, reconcile, semantic
from duckbuild.db import Conn
from duckbuild.web.context import PROJECT_COOKIE, Admin, Ctx, NotFound, Viewer
from duckbuild.web.paths import RESERVED_SLUGS
from duckbuild.web.routes_alerts import recipients_for

router = APIRouter()

SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
REPO_URL = re.compile(r"^(https://[^\s]+|ssh://[^\s]+|git@[\w.-]+:[^\s]+|file:///[^\s]+)$")
PROJECT_DIR = re.compile(r"^(\.|(?!/)(?!.*(^|/)\.\.(/|$))[\w./-]{1,200})$")
DIRECTORIES = {"flights_dir": "flights", "guides_dir": "guides", "dives_dir": "dives", "pages_dir": "pages"}
PROJECT_FIELDS = (
    "slug",
    "name",
    "repo_url",
    "dbt_project_dir",
    "flights_dir",
    "guides_dir",
    "dives_dir",
    "pages_dir",
    "docs_meta_keys",
)
META_KEY = re.compile(r"^[^\s,][^,]{0,59}$")
META_KEYS_MAX = 20
# Pages under /admin/projects/ that a project's own page would hide.
PROJECT_PAGES = frozenset({"new", "import"})
# Pages the picker can return to: lists of the current project. A detail page belongs to one project.
SWITCH_TARGETS = {"/", "/runs", "/flights", "/jobs", "/environments"}


# The picker


@router.post("/projects/switch")
def switch_project(
    ctx: Viewer, project: Annotated[str, Form()], next_path: Annotated[str, Form(alias="next")] = "/"
) -> Response:
    chosen = next((p for p in ctx.projects if p["slug"] == project), None)
    response = RedirectResponse(next_path if next_path in SWITCH_TARGETS else "/", status_code=303)
    if chosen:
        response.set_cookie(
            PROJECT_COOKIE,
            chosen["slug"],
            max_age=365 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=ctx.settings.secure_cookies,
        )
    return response


# Projects


def _project(ctx: Ctx, slug: str) -> dict[str, Any]:
    row = ctx.conn.execute(
        "select p.*, (select count(*) from environments e where e.project_id = p.id) as environment_count"
        " from projects p where p.slug = %s",
        (slug,),
    ).fetchone()
    if row is None:
        raise NotFound()
    return row


def validate_project(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    values = {k: (form.get(k) or "").strip() for k in PROJECT_FIELDS}
    values["dbt_project_dir"] = values["dbt_project_dir"].strip("/") or "."
    for key, usual in DIRECTORIES.items():
        values[key] = values[key].strip("/") or usual
    # `meta.source` is how a key is often written, so it's taken as `source`.
    keys = [k.strip().removeprefix("meta.") for k in values["docs_meta_keys"].split(",")]
    keys = list(dict.fromkeys(k for k in keys if k))
    values["docs_meta_keys"] = ", ".join(keys)
    errs: dict[str, str] = {}
    if len(keys) > META_KEYS_MAX or not all(META_KEY.match(k) for k in keys):
        errs["docs_meta_keys"] = f"Up to {META_KEYS_MAX} keys, separated by commas, such as source, owner."
    if not SLUG.match(values["slug"]):
        errs["slug"] = "Lowercase letters, digits, - and _, starting with a letter."
    elif values["slug"] in RESERVED_SLUGS or values["slug"] in PROJECT_PAGES:
        errs["slug"] = "This word is used by one of the app's own pages, so it can't be a slug."
    if not 1 <= len(values["name"]) <= 60:
        errs["name"] = "Between 1 and 60 characters."
    if not REPO_URL.match(values["repo_url"]):
        errs["repo_url"] = "An https://, ssh:// or git@ URL."
    if not PROJECT_DIR.match(values["dbt_project_dir"]):
        errs["dbt_project_dir"] = "A path inside the repository, such as . or transform."
    # The whole repository would publish every file in it.
    for key, usual in DIRECTORIES.items():
        if values[key] == "." or not PROJECT_DIR.match(values[key]):
            errs[key] = f"A folder inside the repository, such as {usual}."
    return values, errs


@router.get("/admin/repository", include_in_schema=False)
def old_repository_page() -> Response:
    return RedirectResponse("/admin/projects", status_code=301)


def github_instance(conn: Conn) -> dict[str, Any]:
    """What `checks.repo_install` reads: the GitHub App's settings and its last check."""
    row = conn.execute(
        "select github_app_id, github_key_secret_id, github_check_requested_at, github_check_started_at,"
        " github_checked_at, github_check from instance"
    ).fetchone()
    assert row is not None
    return row


def check_repository(conn: Conn, repo_url: str) -> None:
    """Have the worker look for the GitHub App's installation on a new or changed repository."""
    if github.repo_full_name(repo_url):
        checks.request_github(conn)


@router.get("/admin/projects")
def projects_page(ctx: Admin) -> Response:
    rows = ctx.conn.execute(
        "select p.*, (select count(*) from environments e where e.project_id = p.id) as environment_count"
        " from projects p order by lower(p.name), p.id"
    ).fetchall()
    instance = github_instance(ctx.conn)
    for row in rows:
        row["install"] = checks.repo_install(instance, row["repo_url"])
    return ctx.render("admin/projects.html", rows=rows)


@router.get("/admin/projects/new")
def new_project(ctx: Admin) -> Response:
    return ctx.render(
        "admin/project_form.html",
        project=None,
        values={"dbt_project_dir": ".", **DIRECTORIES},
        errors={},
    )


@router.post("/admin/projects")
async def create_project(ctx: Admin) -> Response:
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = validate_project(form)
    if not errs:
        try:
            with ctx.conn.transaction():
                ctx.conn.execute(
                    f"insert into projects ({', '.join(PROJECT_FIELDS)})"
                    f" values ({', '.join(['%s'] * len(PROJECT_FIELDS))})",
                    [values[k] for k in PROJECT_FIELDS],
                )
        except errors.UniqueViolation:
            errs["slug"] = "Another project uses this slug."
    if errs:
        return ctx.render(
            "admin/project_form.html", project=None, values=values, errors=errs, status_code=422
        )
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "project.create", "project", values["slug"], values)
    check_repository(ctx.conn, values["repo_url"])
    return RedirectResponse(f"/admin/projects/{values['slug']}?saved=1", status_code=303)


@router.get("/admin/projects/{slug}")
def show_project(slug: str, ctx: Admin) -> Response:
    """The project's settings, read-only. Its environments are on the Deploy page's Environments tab."""
    ctx.use_project(slug)
    project = _project(ctx, slug)
    counts = ctx.conn.execute(
        "select count(*) as environments from environments where project_id = %s",
        (project["id"],),
    ).fetchone()
    return ctx.render(
        "admin/project.html",
        project=project,
        counts=counts,
        semantic=semantic.status(ctx.conn, project["id"]),
        semantic_queries=semantic.recent_queries(ctx.conn, project["id"]),
        semantic_tables=semantic.TABLES,
        history=history.status(ctx.conn, project["id"]),
        recipients=recipients_for(ctx.conn, project_id=project["id"]),
        install=checks.repo_install(github_instance(ctx.conn), project["repo_url"]),
    )


@router.get("/admin/projects/{slug}/github")
def project_github(slug: str, ctx: Admin) -> Response:
    """Whether the GitHub App is installed on the repository, polled while the worker checks."""
    project = _project(ctx, slug)
    return ctx.render(
        "admin/_project_github.html",
        project=project,
        install=checks.repo_install(github_instance(ctx.conn), project["repo_url"]),
    )


def _form(
    ctx: Ctx,
    project: dict[str, Any] | None,
    values: dict[str, Any],
    errors: dict[str, str],
    status: int = 200,
) -> Response:
    """The project form. Its semantic layer settings are on the edit form only, once it has environments."""
    return ctx.render(
        "admin/project_form.html",
        project=project,
        values=values,
        errors=errors,
        semantic_environments=semantic.environment_choices(ctx.conn, project["id"]) if project else [],
        semantic_connections=semantic.connection_choices(ctx.conn) if project else [],
        semantic_tables=semantic.TABLES,
        history_environments=history.environment_choices(ctx.conn, project["id"]) if project else [],
        status_code=status,
    )


@router.get("/admin/projects/{slug}/edit")
def edit_project(slug: str, ctx: Admin) -> Response:
    project = _project(ctx, slug)
    return _form(ctx, project, project, {})


@router.post("/admin/projects/{slug}")
async def update_project(slug: str, ctx: Admin) -> Response:
    project = _project(ctx, slug)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = validate_project(form)
    semantic_values, semantic_errs = semantic.validate(ctx.conn, project["id"], form)
    history_values, history_errs = history.validate(ctx.conn, project["id"], form)
    values |= semantic_values | history_values
    errs |= semantic_errs | history_errs
    if not errs:
        try:
            with ctx.conn.transaction():
                ctx.conn.execute(
                    f"update projects set {', '.join(f'{k} = %s' for k in PROJECT_FIELDS)} where id = %s",
                    [*(values[k] for k in PROJECT_FIELDS), project["id"]],
                )
        except errors.UniqueViolation:
            errs["slug"] = "Another project uses this slug."
    if errs:
        return _form(ctx, project, values, errs, 422)
    assert ctx.user is not None
    changed = {k: {"from": project[k], "to": values[k]} for k in PROJECT_FIELDS if project[k] != values[k]}
    if changed:
        audit.record(ctx.conn, ctx.user["id"], "project.update", "project", values["slug"], changed)
    if "repo_url" in changed:
        # What was known about the old repository says nothing about the new one.
        ctx.conn.execute("update projects set repo_public = null where id = %s", (project["id"],))
        check_repository(ctx.conn, values["repo_url"])
    semantic.save(ctx.conn, {"id": project["id"], "slug": values["slug"]}, semantic_values, ctx.user["id"])
    history.save(ctx.conn, {"id": project["id"], "slug": values["slug"]}, history_values, ctx.user["id"])
    reconcile.supersede(ctx.conn, project["id"])
    return RedirectResponse(f"/admin/projects/{values['slug']}/edit", status_code=303)


@router.post("/admin/projects/{slug}/delete")
def delete_project(slug: str, ctx: Admin, confirm: Annotated[str, Form()] = "") -> Response:
    project = _project(ctx, slug)
    if confirm != slug:
        return RedirectResponse(f"/admin/projects/{slug}/edit", status_code=303)
    if problem := project_delete_problem(project):
        return _form(ctx, project, project, {"delete": problem}, 422)
    assert ctx.user is not None
    remove_project(ctx.conn, project, ctx.user["id"])
    return RedirectResponse("/admin/projects", status_code=303)


def project_delete_problem(project: dict[str, Any]) -> str | None:
    """Why a project can't be deleted yet, or None. It needs environment_count."""
    if project["environment_count"]:
        return "Delete or move this project's environments first."
    return None


def remove_project(
    conn: Conn, project: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> None:
    """Delete a project with no environments, from the UI or the API. Duckbuild's record only; the repository and
    MotherDuck are left alone."""
    conn.execute("delete from projects where id = %s", (project["id"],))
    operations.record(conn, actor_id, "project.delete", "project", project["slug"], {}, via)


# Connections


def _connection(ctx: Ctx, connection_id: int) -> dict[str, Any]:
    row = ctx.conn.execute(
        "select c.*, s.hint as token_hint, s.created_at as token_set_at,"
        " (select count(*) from environments e where e.connection_id = c.id) as environment_count"
        " from connections c left join secrets s on s.id = c.token_secret_id where c.id = %s",
        (connection_id,),
    ).fetchone()
    if row is None:
        raise NotFound()
    return row


@router.get("/admin/connections")
def connections_page(ctx: Admin) -> Response:
    rows = ctx.conn.execute(
        "select c.*,"
        " (select count(*) from environments e where e.connection_id = c.id) as environment_count"
        " from connections c order by lower(c.organization) nulls last, lower(c.name)"
    ).fetchall()
    return ctx.render("admin/connections.html", rows=rows)


@router.get("/admin/connections/new")
def new_connection(ctx: Admin) -> Response:
    return ctx.render("admin/connection_form.html", connection=None, values={}, errors={})


@router.post("/admin/connections")
async def create_connection(ctx: Admin) -> Response:
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = connections.validate(form)
    if problem := connections.token_problem(ctx.settings, form.get("token", "")):
        errs["token"] = problem
    if not errs:
        assert ctx.user is not None
        created = connections.create(ctx.conn, ctx.settings, ctx.user["id"], values, form.get("token", ""))
        if created is None:
            errs["name"] = "Another connection uses this name."
    if errs:
        return ctx.render(
            "admin/connection_form.html", connection=None, values=values, errors=errs, status_code=422
        )
    if form.get("token", "").strip():
        # Saving the token started its check; its page shows the result as it comes in.
        return RedirectResponse(f"/admin/connections/{created['id']}", status_code=303)
    return RedirectResponse("/admin/connections?saved=1", status_code=303)


@router.get("/admin/connections/{connection_id}")
def edit_connection(connection_id: int, ctx: Admin) -> Response:
    connection = _connection(ctx, connection_id)
    return ctx.render("admin/connection_form.html", connection=connection, values=connection, errors={})


@router.post("/admin/connections/{connection_id}")
async def update_connection(connection_id: int, ctx: Admin) -> Response:
    connection = _connection(ctx, connection_id)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, errs = connections.validate(form)
    if problem := connections.token_problem(ctx.settings, form.get("token", "")):
        errs["token"] = problem
    if not errs:
        try:
            with ctx.conn.transaction():
                ctx.conn.execute(
                    "update connections set name = %s, organization = %s, username = %s,"
                    " updated_at = now() where id = %s",
                    [*(values[k] for k in connections.FIELDS), connection_id],
                )
                if values["username"] != connection["username"]:
                    # Another account, where nothing its environments have built is.
                    ctx.conn.execute(
                        "delete from environment_state s using environments e"
                        " where e.id = s.environment_id and e.connection_id = %s",
                        (connection_id,),
                    )
        except errors.UniqueViolation:
            errs["name"] = "Another connection uses this name."
    if errs:
        return ctx.render(
            "admin/connection_form.html", connection=connection, values=values, errors=errs, status_code=422
        )
    assert ctx.user is not None
    connections.set_token(ctx.conn, ctx.settings, ctx.user["id"], connection, form.get("token", ""))
    changed = {
        k: {"from": connection[k], "to": values[k]} for k in connections.FIELDS if connection[k] != values[k]
    }
    if changed:
        audit.record(ctx.conn, ctx.user["id"], "connection.update", "connection", connection_id, changed)
    if "username" in changed and not form.get("token", "").strip():
        # The last check compared the token with the old name.
        checks.request_connection(ctx.conn, connection_id)
    return RedirectResponse(f"/admin/connections/{connection_id}", status_code=303)


def _check(ctx: Ctx, connection_id: int) -> Response:
    connection = _connection(ctx, connection_id)
    return ctx.render("admin/_connection_check.html", connection=connection)


@router.get("/admin/connections/{connection_id}/check")
def connection_check(connection_id: int, ctx: Admin) -> Response:
    return _check(ctx, connection_id)


@router.post("/admin/connections/{connection_id}/check")
def validate_connection(connection_id: int, ctx: Admin) -> Response:
    _connection(ctx, connection_id)
    checks.request_connection(ctx.conn, connection_id)
    if ctx.request.headers.get("HX-Request"):
        return _check(ctx, connection_id)
    return RedirectResponse(f"/admin/connections/{connection_id}", status_code=303)


@router.post("/admin/connections/{connection_id}/delete")
def delete_connection(connection_id: int, ctx: Admin, confirm: Annotated[str, Form()] = "") -> Response:
    connection = _connection(ctx, connection_id)
    if confirm != connection["name"]:
        return RedirectResponse(f"/admin/connections/{connection_id}", status_code=303)
    if problem := connection_delete_problem(ctx.conn, connection):
        return ctx.render(
            "admin/connection_form.html",
            connection=connection,
            values=connection,
            errors={"delete": problem},
            status_code=422,
        )
    assert ctx.user is not None
    remove_connection(ctx.conn, connection, ctx.user["id"])
    return RedirectResponse("/admin/connections", status_code=303)


def connection_delete_problem(conn: Conn, connection: dict[str, Any]) -> str | None:
    """Why a connection can't be deleted yet, or None. It needs environment_count."""
    if connection["environment_count"]:
        return "Environments still use this connection. Point them at another first."
    semantic_users = conn.execute(
        "select name from projects where semantic_connection_id = %s order by lower(name)",
        (connection["id"],),
    ).fetchall()
    if semantic_users:
        return (
            "The semantic layer of "
            + ", ".join(p["name"] for p in semantic_users)
            + " runs as this connection. Choose another in the project's settings first."
        )
    return None


def remove_connection(
    conn: Conn, connection: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> None:
    """Delete a connection nothing uses, with its sealed token, from the UI or the API. The MotherDuck account and
    its tokens there are left alone."""
    conn.execute("delete from connections where id = %s", (connection["id"],))
    if connection["token_secret_id"]:
        conn.execute("delete from secrets where id = %s", (connection["token_secret_id"],))
    operations.record(
        conn, actor_id, "connection.delete", "connection", connection["id"], {"name": connection["name"]}, via
    )
