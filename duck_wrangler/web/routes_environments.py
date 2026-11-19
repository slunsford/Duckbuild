"""Environments: what each one builds or runs, from which ref, as which service account.

A dbt environment builds with dbt. A flights environment deploys and runs flights, and owns the database they
write to, which dbt environments read; see `ingest`.
"""

import re
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response
from psycopg import errors

from duck_wrangler import audit, connections, ingest, reconcile
from duck_wrangler.db import Conn
from duck_wrangler.web.context import Admin, Ctx, NotFound
from duck_wrangler.web.paths import RESERVED_SLUGS
from duck_wrangler.web.routes_alerts import recipients_for

# A project's environments are listed and created in its settings: /admin/projects/<project>/environments.
router = APIRouter(prefix="/admin/projects/{project}/environments")
# The old top-level paths, which go to the current project's.
legacy = APIRouter(prefix="/environments")
# Pages of one environment live at /<project>/<environment>. Included after every other router, so the
# fixed top-level paths (/runs, /admin, …) are matched first; project slugs can't be one of them.
scoped = APIRouter(prefix="/{project}")

REF_KINDS = {
    "release": "Latest release",
    "prerelease": "Latest release or prerelease",
    "branch": "Branch",
    "tag": "Tag",
}
FIELDS = (
    "slug",
    "name",
    "ref_kind",
    "ref_name",
    "target_database",
    "dbt_target",
    "dbt_schema",
    "dbt_version",
    "source_name",
)
# Everything the form saves, beyond the kind, project and connection.
SAVED = (*FIELDS, "reads_from_id", "reads_nothing")

SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
TARGET = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
GIT_REF = re.compile(r"^(?!.*\.\.)(?!/)[A-Za-z0-9._/-]{1,200}(?<!/)$")
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")
ALIAS = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
ATTACH_SOURCE = re.compile(r"^md:(_share/[A-Za-z0-9_]+/[0-9a-f-]{36}|[A-Za-z_][A-Za-z0-9_]{0,62})$")


def validate(form: dict[str, str], kind: str) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {k: (form.get(k) or "").strip() for k in FIELDS}
    errs: dict[str, str] = {}
    if not SLUG.match(values["slug"]):
        errs["slug"] = "Lowercase letters, digits, - and _, starting with a letter."
    elif values["slug"] in RESERVED_SLUGS:
        errs["slug"] = "This word is used by one of the app's own pages, so it can't be a slug."
    if not values["name"]:
        errs["name"] = "Required."
    if values["ref_kind"] not in REF_KINDS:
        errs["ref_kind"] = "Choose what this environment follows."
    if values["ref_kind"] in ("branch", "tag"):
        if not GIT_REF.match(values["ref_name"]):
            errs["ref_name"] = "Enter a branch or tag name."
    else:
        values["ref_name"] = None
    if not IDENTIFIER.match(values["target_database"]):
        errs["target_database"] = "A database name: letters, digits and _."
    if kind == "flights":
        values.update(
            dbt_target=None, dbt_schema=None, dbt_version=None, reads_from_id=None, reads_nothing=False
        )
        # dbt sources usually call the database by its own name.
        values["source_name"] = values["source_name"] or values["target_database"].lower()
        if not ALIAS.match(values["source_name"]):
            errs["source_name"] = "Lowercase letters, digits and _, as in database: ingest."
        return values, errs
    values["source_name"] = None
    reads = (form.get("reads_from") or "").strip()
    values["reads_from"] = reads
    values["reads_nothing"] = reads == "none"
    values["reads_from_id"] = int(reads) if reads.isdigit() else None
    if reads not in ("", "none") and not reads.isdigit():
        errs["reads_from"] = "Choose a flights environment."
    if not TARGET.match(values["dbt_target"] or ""):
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


def _connections(conn: Conn) -> list[dict[str, Any]]:
    return conn.execute(
        "select c.id, c.name, c.organization, c.service_account, c.token_secret_id is not null as has_token"
        " from connections c order by lower(c.organization) nulls last, lower(c.name)"
    ).fetchall()


def _form_page(
    ctx: Ctx, env: dict[str, Any] | None, values: dict[str, Any], errs: dict[str, str], status: int = 200
) -> Response:
    return ctx.render(
        "environments/form.html",
        env=env,
        tab="environment",
        values=values,
        errors=errs,
        ref_kinds=REF_KINDS,
        connections=_connections(ctx.conn),
        kinds=ingest.KINDS,
        flights=ingest.flights_environments(ctx.conn),
        status_code=status,
    )


def _check_reads_from(ctx: Ctx, values: dict[str, Any], errs: dict[str, str]) -> None:
    """A dbt environment can read from any flights environment, in its project or another."""
    if (
        values.get("reads_from_id")
        and not ctx.conn.execute(
            "select 1 from environments where id = %s and kind = 'flights'", (values["reads_from_id"],)
        ).fetchone()
    ):
        errs["reads_from"] = "Choose a flights environment."


def _saved(ctx: Ctx, env: dict[str, Any], project_id: int) -> None:
    """After an environment is saved: keep a flights environment's share, and make ready plans out of date."""
    ingest.ensure_managed_share(ctx.conn, env)
    reconcile.supersede(ctx.conn, project_id)
    # A dbt environment reading from another project's flights environment changes that project's grants.
    if flights := ingest.reads_from(ctx.conn, env):
        reconcile.supersede(ctx.conn, flights["project_id"])


def _resolve_connection(
    ctx: Ctx, form: dict[str, str], values: dict[str, Any], errs: dict[str, str]
) -> dict[str, Any] | None:
    """The connection the form picks, or the details of a new one to add. Problems go into `errs`."""
    choice = form.get("connection_id", "")
    values["connection_id"] = choice
    if choice == "new":
        new, new_errs = connections.validate({k: form.get(f"new_{k}", "") for k in connections.FIELDS})
        values.update({f"new_{k}": new[k] for k in connections.FIELDS})
        errs.update({f"new_{k}": v for k, v in new_errs.items()})
        if problem := connections.token_problem(ctx.settings, form.get("new_token", "")):
            errs["new_token"] = problem
        return new
    if not choice.isdigit() or not (
        row := ctx.conn.execute("select id from connections where id = %s", (int(choice),)).fetchone()
    ):
        errs["connection_id"] = "Choose a connection, or add a new one."
        return None
    return row


def _connection_id(
    ctx: Ctx, picked: dict[str, Any], form: dict[str, str], errs: dict[str, str]
) -> int | None:
    """Add the new connection if that's what was picked. Returns the id to save on the environment."""
    if "id" in picked:
        return picked["id"]
    assert ctx.user is not None
    created = connections.create(ctx.conn, ctx.settings, ctx.user["id"], picked, form.get("new_token", ""))
    if created is None:
        errs["new_name"] = "Another connection uses this name."
        return None
    return created["id"]


def _load(conn: Conn, project: str, slug: str) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, p.slug as project_slug, p.name as project_name,"
        " c.name as connection_name, c.organization, c.service_account, s.hint as token_hint,"
        " s.created_at as token_set_at"
        " from environments e join projects p on p.id = e.project_id"
        " join connections c on c.id = e.connection_id"
        " left join secrets s on s.id = c.token_secret_id where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


def _attachments(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select id, alias, source from environment_attachments where environment_id = %s order by alias",
        (env_id,),
    ).fetchall()


@legacy.get("", include_in_schema=False)
@legacy.get("/{rest:path}", include_in_schema=False)
def old_environment_paths(ctx: Admin, rest: str = "") -> Response:
    if ctx.project is None:
        return RedirectResponse("/admin/projects/new", status_code=303)
    query = f"?{ctx.request.url.query}" if ctx.request.url.query else ""
    target = (
        f"{ctx.environments_path()}/{rest}"
        if rest in ("new", "reconcile")
        else f"{ctx.project_path()}#environments"
    )
    return RedirectResponse(target + query, status_code=303)


def project_environments(ctx: Ctx, project_id: int) -> dict[str, Any]:
    """What a project's page shows of its environments."""
    envs = ctx.conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, c.name as connection_name, c.service_account,"
        " c.token_secret_id is not null as has_token, p.slug as project_slug"
        " from environments e join connections c on c.id = e.connection_id"
        " join projects p on p.id = e.project_id"
        " where e.project_id = %s order by e.kind = 'flights' desc, e.name",
        (project_id,),
    ).fetchall()
    for env in envs:
        env["reads"] = ingest.reads_from(ctx.conn, env)
    return {"environments": envs, "ref_kinds": REF_KINDS, "plan": reconcile.latest_plan(ctx.conn, project_id)}


@router.get("")
def list_environments(project: str, ctx: Admin) -> Response:
    """They're listed on the project's page."""
    ctx.use_project(project)
    return RedirectResponse(f"{ctx.project_path(project)}#environments", status_code=303)


@router.get("/new")
def new_environment(project: str, ctx: Admin) -> Response:
    ctx.use_project(project)
    kind = ctx.request.query_params.get("kind", "dbt")
    defaults = {"kind": kind if kind in ingest.KINDS else "dbt", "ref_kind": "branch", "ref_name": "main"}
    return _form_page(ctx, None, defaults, {})


@router.post("")
async def create_environment(project: str, ctx: Admin) -> Response:
    current = ctx.use_project(project)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    kind = form.get("kind", "dbt")
    values, errs = validate(form, kind if kind in ingest.KINDS else "dbt")
    values["kind"] = kind
    if kind not in ingest.KINDS:
        errs["kind"] = "Choose what this environment is for."
    _check_reads_from(ctx, values, errs)
    picked = _resolve_connection(ctx, form, values, errs)
    env = None
    if not errs and picked is not None:
        try:
            with ctx.conn.transaction():
                connection_id = _connection_id(ctx, picked, form, errs)
                if connection_id is not None:
                    columns = (*SAVED, "kind", "project_id", "connection_id")
                    env = ctx.conn.execute(
                        f"insert into environments ({', '.join(columns)})"
                        f" values ({', '.join(['%s'] * len(columns))}) returning *",
                        [*(values[k] for k in SAVED), kind, current["id"], connection_id],
                    ).fetchone()
                    assert env is not None
                    _saved(ctx, env, env["project_id"])
        except errors.UniqueViolation:
            errs["slug"] = "Another environment in this project uses this slug."
    if errs or env is None:
        return _form_page(ctx, None, values, errs, 422)
    assert ctx.user is not None
    audit.record(
        ctx.conn,
        ctx.user["id"],
        "environment.create",
        "environment",
        env["slug"],
        {**values, "kind": kind, "project_id": current["id"]},
    )
    return RedirectResponse(ctx.env_path(project, env["slug"]), status_code=303)


@scoped.get("/{slug}")
def show_environment(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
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
        " j.name as job_name, p.repo_url from runs r left join jobs j on j.id = r.job_id"
        " join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " where r.environment_id = %s order by r.id desc limit 10",
        (env["id"],),
    ).fetchall()
    flights = ingest.reads_from(ctx.conn, env)
    return ctx.render(
        "environments/detail.html",
        env=env,
        reads=ingest.attachment(ctx.conn, env),
        reads_from=flights,
        readers=[r for f in ingest.same_database(ctx.conn, env) for r in ingest.readers(ctx.conn, f)]
        if env["kind"] == "flights"
        else [],
        flights=ingest.flights_environment(ctx.conn, env["id"]) if env["kind"] == "flights" else None,
        attachments=_attachments(ctx.conn, env["id"]),
        ref_kinds=REF_KINDS,
        jobs=jobs,
        recent_runs=recent,
        recipients=recipients_for(ctx.conn, environment_id=env["id"]),
    )


@scoped.get("/{slug}/edit")
def edit_environment(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    reads = "none" if env["reads_nothing"] else str(env["reads_from_id"] or "")
    return _form_page(ctx, env, {**env, "connection_id": str(env["connection_id"]), "reads_from": reads}, {})


@scoped.get("/{slug}/edit/databases")
def edit_databases(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    return ctx.render(
        "environments/databases.html",
        env=env,
        tab="databases",
        attachments=_attachments(ctx.conn, env["id"]),
        derived=ingest.attachment(ctx.conn, env),
        owned=reconcile.owned(ctx.conn, env),
        error=None,
        form={},
    )


@scoped.get("/{slug}/edit/alerts")
def edit_alerts(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    return ctx.render(
        "environments/alerts.html",
        env=env,
        tab="alerts",
        recipients=recipients_for(ctx.conn, environment_id=env["id"]),
        recipients_url=f"{ctx.env_path(project, slug)}/recipients",
    )


@scoped.post("/{slug}")
async def update_environment(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    # What an environment is for is fixed when it's created.
    values, errs = validate(form, env["kind"])
    _check_reads_from(ctx, values, errs)
    picked = _resolve_connection(ctx, form, values, errs)
    before = ingest.reads_from(ctx.conn, env)
    if not errs and picked is not None:
        try:
            with ctx.conn.transaction():
                connection_id = _connection_id(ctx, picked, form, errs)
                if connection_id is not None:
                    ctx.conn.execute(
                        f"update environments set {', '.join(f'{k} = %s' for k in SAVED)},"
                        " connection_id = %s, updated_at = now() where id = %s",
                        [*(values[k] for k in SAVED), connection_id, env["id"]],
                    )
                    values["connection_id"] = connection_id
                    _saved(ctx, {**env, **values}, env["project_id"])
                    if before:
                        reconcile.supersede(ctx.conn, before["project_id"])
        except errors.UniqueViolation:
            errs["slug"] = "Another environment in this project uses this slug."
    if errs:
        return _form_page(ctx, env, values, errs, 422)
    assert ctx.user is not None
    changed = {k: {"from": env[k], "to": values[k]} for k in (*SAVED, "connection_id") if env[k] != values[k]}
    if changed:
        audit.record(ctx.conn, ctx.user["id"], "environment.update", "environment", values["slug"], changed)
    return RedirectResponse(ctx.env_path(project, values["slug"]), status_code=303)


@scoped.post("/{slug}/delete")
def delete_environment(project: str, slug: str, ctx: Admin, confirm: Annotated[str, Form()] = "") -> Response:
    env = _load(ctx.conn, project, slug)
    if confirm != slug:
        return RedirectResponse(f"{ctx.env_path(project, slug)}/edit", status_code=303)
    assert ctx.user is not None
    # Removes Duck Wrangler's record only. Databases and shares in MotherDuck are left alone.
    # The connection stays: other environments may use it.
    ctx.conn.execute("delete from environments where id = %s", (env["id"],))
    audit.record(ctx.conn, ctx.user["id"], "environment.delete", "environment", slug)
    return RedirectResponse(f"{ctx.project_path(project)}#environments", status_code=303)


# Attachments: returned as a partial so htmx can swap the list in place.


def _attachments_partial(ctx: Ctx, env: dict[str, Any], error: str | None = None, form=None) -> Response:
    return ctx.render(
        "environments/_attachments.html",
        env=env,
        attachments=_attachments(ctx.conn, env["id"]),
        derived=ingest.attachment(ctx.conn, env),
        error=error,
        form=form or {},
        status_code=422 if error else 200,
    )


@scoped.post("/{slug}/attachments")
def add_attachment(
    project: str,
    slug: str,
    alias: Annotated[str, Form()],
    source: Annotated[str, Form()],
    ctx: Admin,
) -> Response:
    env = _load(ctx.conn, project, slug)
    alias, source = alias.strip(), source.strip()
    form = {"alias": alias, "source": source}
    if not ALIAS.match(alias):
        return _attachments_partial(ctx, env, "Aliases are lowercase letters, digits and _.", form)
    derived = ingest.attachment(ctx.conn, env)
    if derived and derived["alias"] == alias:
        return _attachments_partial(
            ctx, env, f"{alias} is where this environment reads {derived['flights']['name']}'s data.", form
        )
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


@scoped.post("/{slug}/attachments/{attachment_id}/delete")
def remove_attachment(project: str, slug: str, attachment_id: int, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    row = ctx.conn.execute(
        "delete from environment_attachments where id = %s and environment_id = %s returning alias, source",
        (attachment_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.detach", "environment", slug, row)
    return _attachments_partial(ctx, env)
