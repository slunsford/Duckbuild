"""Local development: the Local Development tab of a project's settings, and the profile its developers download.

Admins say where developers build and what each target reads. Everyone who builds the project gets its profiles.yml,
with the steps to set up a machine, from that tab or from their Account page.
"""

import html
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from duckbuild import audit, history, ingest, local, personal_tokens, reconcile
from duckbuild.db import Conn
from duckbuild.web import routes_environments as environments
from duckbuild.web.context import Admin, Ctx, NotFound, Operator

router = APIRouter(prefix="/admin/projects/{slug}/local")
# What developers use, at /projects/<project>.
developing = APIRouter(prefix="/projects/{slug}")


def check_targets(
    rows: list[dict[str, Any]], flights_name: Callable[[dict[str, Any]], str | None] = lambda source: None
) -> list[str]:
    """What's wrong with a project's targets. Makes the first the default if none is. `flights_name` gives the alias
    of a source that's an environment's raw data."""
    problems: list[str] = []
    seen: set[str] = set()
    for t in rows:
        name = t["name"] or "A target"
        if not environments.TARGET.match(t["name"]):
            problems.append(f"{name} needs a name of lowercase letters, digits, - and _.")
        elif t["name"] in seen:
            problems.append(f"{name} is used twice.")
        seen.add(t["name"])
        if t["builds_into"] not in ("motherduck", "file"):
            problems.append(f"{name} builds into MotherDuck or a DuckDB file.")
        if not environments.IDENTIFIER.match(t["database"]):
            problems.append(f"{name} needs a database name of letters, digits and _.")
        if t["schema"] and not environments.IDENTIFIER.match(t["schema"]):
            problems.append(f"{name}'s schema can have letters, digits and _.")
        problems += environments.check_sources(name, t["sources"], flights_name)
        for s in t["sources"]:
            if (
                t["builds_into"] == "file"
                and (s["source"] or "").removeprefix("./") == f"{t['database']}.duckdb"
            ):
                problems.append(f"{name} builds into the file it reads.")
    default = next((t for t in rows if t["is_default"]), rows[0] if rows else None)
    for t in rows:
        t["is_default"] = t is default
    return problems


def validate(form: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """The profile's name and threads. Any name dbt_project.yml gives is fine, so there's nothing to check in it."""
    errs: dict[str, str] = {}
    threads = str(form.get("threads") or "4").strip()
    if not threads.isdigit() or not 1 <= int(threads) <= 64:
        errs["threads"] = "A number from 1 to 64."
    return {
        "profile_name": str(form.get("profile_name") or "").strip() or None,
        "threads": threads if errs else int(threads),
    }, errs


def _read_targets(data, conn: Conn, project_id: int, errs: dict[str, str]) -> list[dict[str, Any]]:
    """The form's targets, in order, with each one's source databases. Problems go into errs["targets"], all at once."""
    sources: dict[str, list[dict[str, Any]]] = {}
    for s in environments.source_rows(data, "source", ("target", "reads", "db", "file", "alias"), files=True):
        sources.setdefault(s.pop("target"), []).append(s)
    rows: list[dict[str, Any]] = [
        {
            "name": t["name"],
            "builds_into": t["builds"],
            "database": t["db"],
            "schema": t["schema"] or None,
            "is_default": t["key"] == data.get("target_default"),
            "sources": sources.get(t["key"], []),
        }
        for t in environments.form_rows(data, "target", ("key", "name", "builds", "db", "schema"))
    ]
    problems = check_targets(rows, environments.flights_namer(conn, project_id))
    problems += environments.known_flights(conn, [s for t in rows for s in t["sources"]])
    if problems:
        errs["targets"] = " ".join(problems)
    return rows


def profile_for(ctx: Ctx, project: dict[str, Any], target: str | None = None) -> dict[str, Any] | None:
    """What the profile panel shows the person looking at it, or None if the project has no targets."""
    assert ctx.user is not None
    profile = local.build(ctx.conn, project["id"], target)
    if profile is None:
        return None
    return {
        "local_project": project,
        "profile": profile,
        "create": personal_tokens.creation(ctx.conn, ctx.user["id"], profile["databases"], project["id"]),
    }


# The tab


def _page(
    ctx: Ctx,
    project: dict[str, Any],
    values: dict[str, Any] | None = None,
    errs: dict[str, str] | None = None,
) -> Response:
    saved = local.settings(ctx.conn, project["id"])
    shown = profile_for(ctx, project)
    prompted = bool(ctx.request.query_params.get("reconcile"))
    return ctx.render(
        "admin/project_local.html",
        project=project,
        set_up=shown is not None,
        values=values
        or (saved if shown else {**saved, "targets": local.new_targets(ctx.conn, project["id"])}),
        errors=errs or {},
        flights=ingest.flights_environments(ctx.conn),
        history=history.status(ctx.conn, project["id"]),
        developers=ingest.developers(ctx.conn, project["id"]),
        grantee_types=reconcile.GRANTEE_TYPES,
        reconcile_project=local.reconcile_project(ctx.conn, project) if prompted else None,
        status_code=422 if errs else 200,
        **(shown or {}),
    )


@router.get("")
def show(slug: str, ctx: Admin) -> Response:
    return _page(ctx, ctx.use_project(slug))


@router.post("")
async def save(slug: str, ctx: Admin) -> Response:
    """Save the targets, profile name and threads. The first save sets local development up, and one without targets
    turns it off."""
    project = ctx.use_project(slug)
    data = await ctx.request.form()
    values, errs = validate(dict(data))
    values["targets"] = _read_targets(data, ctx.conn, project["id"], errs)
    if errs:
        return _page(ctx, project, values, errs)
    assert ctx.user is not None
    changed = local.save(ctx.conn, project, values, ctx.user["id"])
    prompt = "?reconcile=1" if changed.get("reads") else ""
    return RedirectResponse(f"/admin/projects/{slug}/local{prompt}", status_code=303)


@router.post("/profile")
def fill_in_profile(
    slug: str,
    ctx: Admin,
    profile: Annotated[str, Form()] = "",
    profile_name: Annotated[str, Form()] = "",
    threads: Annotated[str, Form()] = "",
) -> Response:
    """The form's fields filled in from a profiles.yml, to look over and save. Nothing is saved here."""
    project = ctx.use_project(slug)
    try:
        values = local.read_profile(ctx.conn, project["id"], profile, profile_name.strip())
    except local.ProfileError as e:
        # Beside what was pasted, which stays to be corrected.
        return PlainTextResponse(
            html.escape(str(e)), 422, {"HX-Retarget": "#profile-error", "HX-Reswap": "innerHTML"}
        )
    values["threads"] = values["threads"] or threads
    problems = check_targets(values["targets"], environments.flights_namer(ctx.conn, project["id"]))
    return ctx.render(
        "local/_profile_filled.html",
        values=values,
        notes=values["notes"],
        errors={"targets": " ".join(problems)} if problems else {},
        flights=ingest.flights_environments(ctx.conn),
        history=history.status(ctx.conn, project["id"]),
    )


# The MotherDuck users and roles developers have


def _developers(
    ctx: Ctx, project: dict[str, Any], error: str | None = None, form: dict[str, str] | None = None
) -> Response:
    if not error:
        local.grants_changed(ctx.conn, project["id"])
    return ctx.render(
        "local/_developers.html",
        project=project,
        reconcile_project=None if error else local.reconcile_project(ctx.conn, project),
        developers=ingest.developers(ctx.conn, project["id"]),
        grantee_types=reconcile.GRANTEE_TYPES,
        error=error,
        form=form or {},
        status_code=422 if error else 200,
    )


@router.post("/developers")
def add_developer(
    slug: str, ctx: Admin, grantee_type: Annotated[str, Form()], grantee: Annotated[str, Form()]
) -> Response:
    project = ctx.use_project(slug)
    form = {"grantee_type": grantee_type, "grantee": grantee.strip()}
    if grantee_type not in reconcile.GRANTEE_TYPES or not reconcile.GRANTEE.match(form["grantee"]):
        return _developers(ctx, project, "Choose user or role, and give its MotherDuck name.", form)
    row = ctx.conn.execute(
        "insert into local_developers (project_id, grantee_type, grantee) values (%s, %s, %s)"
        " on conflict do nothing returning id",
        (project["id"], grantee_type, form["grantee"]),
    ).fetchone()
    if row is None:
        return _developers(ctx, project, f"The {grantee_type} {form['grantee']} is already listed.", form)
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "project.add_developer", "project", slug, form)
    return _developers(ctx, project)


@router.post("/developers/{developer_id}/delete")
def remove_developer(slug: str, developer_id: int, ctx: Admin) -> Response:
    project = ctx.use_project(slug)
    row = ctx.conn.execute(
        "delete from local_developers where id = %s and project_id = %s returning grantee_type, grantee",
        (developer_id, project["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "project.remove_developer", "project", slug, row)
    return _developers(ctx, project)


# The profile


def _profile(ctx: Ctx, slug: str, target: str | None = None) -> dict[str, Any]:
    shown = profile_for(ctx, ctx.use_project(slug), target)
    if shown is None:
        raise NotFound()
    return shown


@developing.get("/profiles.yml")
def download_profile(slug: str, ctx: Operator, target: str | None = None) -> Response:
    """The developer's profiles.yml, with the default target they chose. It holds no secret."""
    return PlainTextResponse(
        _profile(ctx, slug, target)["profile"]["file"],
        media_type="application/yaml",
        headers={
            "Content-Disposition": 'attachment; filename="profiles.yml"',
            "Cache-Control": "no-store",
        },
    )


@developing.get("/local-setup")
def setup(slug: str, ctx: Operator, target: str | None = None) -> Response:
    """The profile panel on its own, for redrawing it with another default target."""
    return ctx.render("local/_profile.html", **_profile(ctx, slug, target))


def _create_database(ctx: Ctx, shown: dict[str, Any]) -> Response:
    return ctx.render("local/_create_database.html", **shown, several=len(shown["profile"]["databases"]) > 1)


@developing.get("/create-database")
def database_creation(slug: str, ctx: Operator) -> Response:
    return _create_database(ctx, _profile(ctx, slug))


@developing.post("/create-database")
def create_database(slug: str, ctx: Operator, token: Annotated[int, Form()]) -> Response:
    """Create the databases the project's targets build into, in the person's own MotherDuck account."""
    shown = _profile(ctx, slug)
    assert ctx.user is not None
    databases = shown["profile"]["databases"]
    if not databases or not personal_tokens.create_databases(
        ctx.conn, ctx.user["id"], token, databases, shown["local_project"]
    ):
        raise NotFound()
    if ctx.request.headers.get("HX-Request"):
        return _create_database(ctx, _profile(ctx, slug))
    return RedirectResponse("/account/local", status_code=303)
