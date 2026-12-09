"""Environments: what each one builds or runs, from which ref, as which service account.

A dbt environment builds with dbt. A flights environment deploys and runs flights, and owns the database they
write to, which dbt environments read; see `ingest`. A guides or dives environment publishes the repository's guides
or dives to MotherDuck, and owns no database.
"""

import html
import re
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from psycopg import errors

from duckbuild import (
    audit,
    connections,
    dbt_versions,
    history,
    ingest,
    local,
    operations,
    personal_tokens,
    reconcile,
    semantic,
    tasks,
)
from duckbuild.db import Conn
from duckbuild.web import routes_dives, routes_flights, routes_guides, routes_tasks
from duckbuild.web.context import Admin, Ctx, NotFound, Operator
from duckbuild.web.paths import RESERVED_SLUGS
from duckbuild.web.routes_alerts import recipients_for

# A project's environments are listed, on the Deploy page's Environments tab, and created at
# /projects/<project>/environments. Everyone signed in can see them; only admins change them.
router = APIRouter(prefix="/projects/{project}/environments")
# /environments: the current project's.
legacy = APIRouter(prefix="/environments")
# Pages of one environment live at /<project>/<environment>. Included after every other router, so the
# fixed top-level paths (/runs, /admin, …) are matched first; project slugs can't be one of them.
scoped = APIRouter(prefix="/{project}")

REF_KINDS = {
    "release": "Latest Release",
    "prerelease": "Latest Release or Prerelease",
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
    "profile_name",
    "threads",
    "flights_dir",
    "guides_dir",
    "dives_dir",
    "flight_database_key",
    "snapshot_keep_days",
    "pr_flight_minutes",
)
# Everything the form saves, beyond the kind, project and connection.
SAVED = (
    *FIELDS,
    "production",
    "for_viewers",
    "github_deployments",
    "deploy_without_snapshot",
)
# What a new flights environment's deploy settings start as, and what the other kinds keep.
FLIGHT_DEFAULTS = {
    "flight_database_key": "TARGET_DATABASE",
    "snapshot_keep_days": 30,
    "pr_flight_minutes": 10,
    "deploy_without_snapshot": False,
}
# Fields whose change reconcile has to carry to MotherDuck: what a dbt or flights environment owns and runs as.
# What it reads, which decides shares' grants, is its source databases.
RECONCILED = ("target_database", "connection_id")

SLUG = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
TARGET = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
GIT_REF = re.compile(r"^(?!.*\.\.)(?!/)[A-Za-z0-9._/-]{1,200}(?<!/)$")
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")
ALIAS = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
FLIGHTS_DIR = re.compile(r"^(?!/)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}(?<!/)$")
FLIGHT_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
# A path on a developer's machine, relative to where dbt runs or from their home folder or root.
SOURCE_FILE = re.compile(r"^[A-Za-z0-9._~/-][A-Za-z0-9._~/ -]{0,190}\.duckdb$")
ATTACH_SOURCE = re.compile(r"^md:(_share/[A-Za-z0-9_]+/[0-9a-f-]{36}|[A-Za-z_][A-Za-z0-9_]{0,62})$")


def _validate_flight_deploys(values: dict[str, Any], errs: dict[str, str]) -> None:
    values["flight_database_key"] = values["flight_database_key"] or None
    key = values["flight_database_key"]
    if key is not None and (not FLIGHT_KEY.match(key) or key.upper().startswith("MOTHERDUCK_")):
        errs["flight_database_key"] = "A config name such as TARGET_DATABASE, not one of MotherDuck's own."
    for name, low, high, message in (
        ("snapshot_keep_days", 1, 3650, "A number of days from 1 to 3,650."),
        ("pr_flight_minutes", 1, 240, "A number of minutes from 1 to 240."),
    ):
        raw = str(values[name] or FLIGHT_DEFAULTS[name])
        if raw.isdigit() and low <= int(raw) <= high:
            values[name] = int(raw)
        else:
            errs[name] = message


def validate(form: dict[str, str], kind: str) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {k: (form.get(k) or "").strip() for k in FIELDS}
    # Only a dbt environment's jobs build what BI reads, so only it can be shown to viewers.
    values["for_viewers"] = kind == "dbt" and form.get("for_viewers") in ("on", "true")
    # So only a dbt environment can be the project's production.
    values["production"] = kind == "dbt" and form.get("production") in ("on", "true")
    # A local environment ships nothing, so there's nothing to report.
    values["github_deployments"] = kind != "local" and form.get("github_deployments") in ("on", "true")
    # Any name dbt_project.yml gives is fine, so there's nothing to check. Only a local environment has one.
    values["profile_name"] = values["profile_name"] or None if kind == "local" else None
    errs: dict[str, str] = {}
    if not SLUG.match(values["slug"]):
        errs["slug"] = "Lowercase letters, digits, - and _, starting with a letter."
    elif values["slug"] in RESERVED_SLUGS:
        errs["slug"] = "This word is used by one of the app's own pages, so it can't be a slug."
    if not values["name"]:
        errs["name"] = "Required."
    values["guides_dir"] = values["guides_dir"].strip("/") or "guides"
    values["dives_dir"] = values["dives_dir"].strip("/") or "dives"
    values["deploy_without_snapshot"] = form.get("deploy_without_snapshot") in ("on", "true")
    if kind == "flights":
        _validate_flight_deploys(values, errs)
    else:
        values.update(FLIGHT_DEFAULTS)
    if kind == "local":
        # Developers build from whatever they have checked out, so it follows no ref.
        values.update(ref_kind="release", ref_name=None)
    elif values["ref_kind"] not in REF_KINDS:
        errs["ref_kind"] = "Choose what this environment follows."
    elif values["ref_kind"] in ("branch", "tag"):
        if not GIT_REF.match(values["ref_name"]):
            errs["ref_name"] = "Enter a branch or tag name."
    else:
        values["ref_name"] = None
    if kind in ingest.PUBLISHING:
        # It publishes guides or dives and builds nothing, so it has no database or dbt settings.
        values.update(
            target_database=None,
            dbt_target=None,
            dbt_schema=None,
            dbt_version=None,
            source_name=None,
            flights_dir="flights",
            threads=4,
        )
        values.update({"dives_dir": "dives"} if kind == "guides" else {"guides_dir": "guides"})
        directory = f"{kind}_dir"
        if not FLIGHTS_DIR.match(values[directory]):
            errs[directory] = f"A directory in the repository, such as {kind}."
        return values, errs
    values["guides_dir"] = "guides"
    values["dives_dir"] = "dives"
    if kind == "local":
        _validate_local(form, values, errs)
        return values, errs
    values["threads"] = 4
    if not IDENTIFIER.match(values["target_database"]):
        errs["target_database"] = "A database name: letters, digits and _."
    elif problem := reconcile.protected_problem(values["target_database"]):
        errs["target_database"] = problem
    if kind == "flights":
        values.update(dbt_target=None, dbt_schema=None, dbt_version=None)
        values["flights_dir"] = values["flights_dir"].strip("/") or "flights"
        if not FLIGHTS_DIR.match(values["flights_dir"]):
            errs["flights_dir"] = "A directory in the repository, such as flights."
        # dbt sources usually call the database by its own name.
        values["source_name"] = values["source_name"] or values["target_database"].lower()
        if not ALIAS.match(values["source_name"]):
            errs["source_name"] = "Lowercase letters, digits and _, as in database: ingest."
        return values, errs
    values["source_name"] = None
    values["flights_dir"] = "flights"
    if not TARGET.match(values["dbt_target"] or ""):
        errs["dbt_target"] = "Lowercase letters, digits, - and _."
    if not values["dbt_schema"]:
        values["dbt_schema"] = None
    elif not IDENTIFIER.match(values["dbt_schema"]):
        errs["dbt_schema"] = "A schema name: letters, digits and _, or leave it empty."
    # The picker: the instance's dbt (empty), an installed version, or another typed in.
    if values["dbt_version"] == "other":
        values["dbt_version"] = (form.get("dbt_version_other") or "").strip().removeprefix("v")
        if not values["dbt_version"]:
            errs["dbt_version"] = "Type the version to pin, such as 2.0.11."
    if not values["dbt_version"]:
        values["dbt_version"] = None
    elif not VERSION.match(values["dbt_version"]):
        errs["dbt_version"] = "A version such as 2.0.11."
    return values, errs


def _validate_local(form: dict[str, str], values: dict[str, Any], errs: dict[str, str]) -> None:
    """A local environment's threads. Where it builds and what it reads are its targets' own, and
    developers install the dbt version production uses, so it has none of those itself."""
    values.update(
        target_database=None,
        dbt_target=None,
        dbt_schema=None,
        dbt_version=None,
        source_name=None,
        flights_dir="flights",
    )
    threads = str(values["threads"] or "4")
    values["threads"] = int(threads) if threads.isdigit() else threads
    if not isinstance(values["threads"], int) or not 1 <= values["threads"] <= 64:
        errs["threads"] = "A number from 1 to 64."


def check_targets(
    rows: list[dict[str, Any]], flights_name: Callable[[dict[str, Any]], str | None] = lambda source: None
) -> list[str]:
    """What's wrong with a local environment's targets. Makes the first the default if none is. `flights_name` gives
    the alias of a source that's a flights environment."""
    if not rows:
        return ["Add at least one target."]
    problems: list[str] = []
    seen: set[str] = set()
    for t in rows:
        name = t["name"] or "A target"
        if not TARGET.match(t["name"]):
            problems.append(f"{name} needs a name of lowercase letters, digits, - and _.")
        elif t["name"] in seen:
            problems.append(f"{name} is used twice.")
        seen.add(t["name"])
        if t["builds_into"] not in ("motherduck", "file"):
            problems.append(f"{name} builds into MotherDuck or a DuckDB file.")
        if not IDENTIFIER.match(t["database"]):
            problems.append(f"{name} needs a database name of letters, digits and _.")
        if t["schema"] and not IDENTIFIER.match(t["schema"]):
            problems.append(f"{name}'s schema can have letters, digits and _.")
        problems += check_sources(name, t["sources"], flights_name)
        for s in t["sources"]:
            if (
                t["builds_into"] == "file"
                and (s["source"] or "").removeprefix("./") == f"{t['database']}.duckdb"
            ):
                problems.append(f"{name} builds into the file it reads.")
    default = next((t for t in rows if t["is_default"]), rows[0])
    for t in rows:
        t["is_default"] = t is default
    return problems


def check_sources(
    name: str, rows: list[dict[str, Any]], flights_name: Callable[[dict[str, Any]], str | None]
) -> list[str]:
    """What's wrong with a list of source databases, each problem a sentence about `name`, which reads them."""
    problems: list[str] = []
    aliases: set[str] = set()
    for s in rows:
        source = s["source"] or ""
        if s["reads"] == "flights" and not (s.get("reads_from_id") or s.get("flights")):
            problems.append(f"{name} needs a flights environment chosen for each flights row.")
        elif s["reads"] == "database" and not ATTACH_SOURCE.match(source):
            problems.append(f"{name} reads md:<database> or a share URL, md:_share/<name>/<id>.")
        elif s["reads"] == "file" and not SOURCE_FILE.match(source):
            problems.append(f"{name} reads a .duckdb file, such as raw/ingest.duckdb.")
        elif s["reads"] in ("database", "file") and not ALIAS.match(s["alias"]):
            problems.append(f"{name}'s alias for {source} needs lowercase letters, digits and _.")
        alias = s["alias"] or (history.DATABASE if s["reads"] == "history" else flights_name(s))
        if alias and alias in aliases:
            problems.append(f"{name} has two source databases called {alias}.")
        aliases.add(alias or "")
    return problems


def flights_namer(conn: Conn, project_id: int) -> Callable[[dict[str, Any]], str | None]:
    def name(source: dict[str, Any]) -> str | None:
        flights = ingest.source_flights(conn, project_id, source)
        return flights["source_name"] if flights else None

    return name


def _source_rows(data, prefix: str, columns: tuple[str, ...], files: bool) -> list[dict[str, Any]]:
    """Source database rows from the form, each with what it reads and, for a database, share or file, its
    source and alias. A flights row's reads is the flights environment's id, or empty for the project's only one."""
    out = []
    for s in _form_rows(data, prefix, columns):
        kinds = ("history", "database", "file") if files else ("history", "database")
        reads = s["reads"] if s["reads"] in kinds else "flights"
        source = {"database": s["db"], "file": s.get("file", "")}.get(reads)
        out.append(
            {
                **({"target": s["target"]} if "target" in s else {}),
                "reads": reads,
                "reads_from_id": int(s["reads"]) if s["reads"].isdigit() else None,
                "source": source,
                "alias": None if source is None else s["alias"] or local.default_alias(source),
            }
        )
    return out


def _known_flights(conn: Conn, rows: list[dict[str, Any]]) -> list[str]:
    known = {None, *(f["id"] for f in ingest.flights_environments(conn))}
    return (
        ["Choose a flights environment that exists."]
        if any(s["reads_from_id"] not in known for s in rows)
        else []
    )


def _form_rows(data, prefix: str, columns: tuple[str, ...]) -> list[dict[str, str]]:
    """Rows of fields that repeat, such as target_name and target_schema, one dict per row."""
    rows = zip(*(data.getlist(f"{prefix}_{c}") for c in columns), strict=False)
    return [dict(zip(columns, (str(v).strip() for v in row), strict=True)) for row in rows]


def read_targets(
    data, conn: Conn, values: dict[str, Any], kind: str, project_id: int, errs: dict[str, str]
) -> None:
    """The form's targets, in order, with each one's source databases. Only a local environment's are checked and
    saved, but the rest are kept for the form to show again. Problems go into errs["targets"], all at once."""
    sources: dict[str, list[dict[str, Any]]] = {}
    for s in _source_rows(data, "source", ("target", "reads", "db", "file", "alias"), files=True):
        sources.setdefault(s.pop("target"), []).append(s)
    rows = [
        {
            "name": t["name"],
            "builds_into": t["builds"],
            "database": t["db"],
            "schema": t["schema"] or None,
            "is_default": t["key"] == data.get("target_default"),
            "sources": sources.get(t["key"], []),
        }
        for t in _form_rows(data, "target", ("key", "name", "builds", "db", "schema"))
    ]
    values["targets"] = rows
    if kind != "local":
        return
    problems = check_targets(rows, flights_namer(conn, project_id))
    problems += _known_flights(conn, [s for t in rows for s in t["sources"]])
    if problems:
        errs["targets"] = " ".join(problems)


def read_sources(
    data, conn: Conn, values: dict[str, Any], kind: str, project_id: int, errs: dict[str, str]
) -> None:
    """A dbt environment's source databases, in order. Problems go into errs["sources"], all at once."""
    if kind not in ingest.READING:
        values["sources"] = []
        return
    rows = _source_rows(data, "read", ("reads", "db", "alias"), files=False)
    values["sources"] = rows
    problems = check_sources("It", rows, flights_namer(conn, project_id)) + _known_flights(conn, rows)
    if problems:
        errs["sources"] = " ".join(problems)


CONFIG_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


def read_flight_config(data, values: dict[str, Any], kind: str, errs: dict[str, str]) -> None:
    """The config a flights environment gives its flights, as {name, value} rows. Blank rows are skipped."""
    if kind != "flights":
        values["flight_config"] = []
        return
    names = [str(n).strip() for n in data.getlist("config_name")]
    found = [str(v) for v in data.getlist("config_value")]
    rows = [{"name": n, "value": v} for n, v in zip(names, found, strict=False) if n or v.strip()]
    values["flight_config"] = rows
    problems: list[str] = []
    seen: set[str] = set()
    for row in rows:
        name = row["name"]
        if not CONFIG_NAME.match(name):
            problems.append(
                f"{name or 'A row'} needs a name of letters, digits and _, not starting with a digit."
            )
        elif name.upper().startswith("MOTHERDUCK_"):
            problems.append(f"{name}: MotherDuck sets the MOTHERDUCK_ variables itself.")
        elif name in seen:
            problems.append(f"{name} is used twice.")
        if len(row["value"]) > 4000:
            problems.append(f"{name}'s value is longer than 4,000 characters.")
        seen.add(name)
    if problems:
        errs["flight_config"] = " ".join(problems)


def flight_config(conn: Conn, env_id: int) -> list[dict[str, str]]:
    return conn.execute(
        "select name, value from environment_flight_config where environment_id = %s order by name", (env_id,)
    ).fetchall()


def save_flight_config(conn: Conn, env: dict[str, Any], rows: list[dict[str, str]], actor_id: int) -> bool:
    """Make the environment's flight config exactly these rows. Returns whether anything changed."""
    have = {r["name"]: r["value"] for r in flight_config(conn, env["id"])}
    want = {r["name"]: r["value"] for r in rows}
    if have == want:
        return False
    conn.execute("delete from environment_flight_config where environment_id = %s", (env["id"],))
    for name, value in want.items():
        conn.execute(
            "insert into environment_flight_config (environment_id, name, value) values (%s, %s, %s)",
            (env["id"], name, value),
        )
    audit.record(
        conn,
        actor_id,
        "environment.flight_config",
        "environment",
        env["slug"],
        {
            "set": sorted(k for k in want if have.get(k) != want[k]),
            "removed": sorted(have.keys() - want.keys()),
        },
    )
    return True


def save_sources(conn: Conn, env: dict[str, Any], rows: list[dict[str, Any]], actor_id: int) -> bool:
    """Make a dbt environment read exactly these source databases. Returns whether anything changed."""
    if env["kind"] not in ingest.READING:
        return False
    before = local.describe_sources(conn, env["project_id"], ingest.sources(conn, env["id"]))
    if not ingest.save_sources(conn, env["id"], rows):
        return False
    after = local.describe_sources(conn, env["project_id"], rows)
    audit.record(
        conn, actor_id, "environment.sources", "environment", env["slug"], {"from": before, "to": after}
    )
    return True


def _connections(conn: Conn) -> list[dict[str, Any]]:
    return conn.execute(
        "select c.id, c.name, c.organization, c.username, c.token_secret_id is not null as has_token"
        " from connections c order by lower(c.organization) nulls last, lower(c.name)"
    ).fetchall()


def take_production(conn: Conn, project_id: int, env_id: int | None, production: bool) -> None:
    """Before an environment is saved as its project's production, the one that was production stops being it."""
    if production:
        conn.execute(
            "update environments set production = false"
            " where project_id = %s and production and id is distinct from %s",
            (project_id, env_id),
        )


def production_of(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """A project's production environment, if it has one."""
    return conn.execute(
        "select id, slug, name from environments where project_id = %s and production", (project_id,)
    ).fetchone()


def _form_page(
    ctx: Ctx, env: dict[str, Any] | None, values: dict[str, Any], errs: dict[str, str], status: int = 200
) -> Response:
    assert ctx.project is not None
    return ctx.render(
        "environments/form.html",
        env=env,
        production=production_of(ctx.conn, env["project_id"] if env else ctx.project["id"]),
        tab="settings",
        reconcile_project=_reconcile_project(ctx, env) if env else None,
        values=values,
        errors=errs,
        ref_kinds=REF_KINDS,
        connections=_connections(ctx.conn),
        kinds=ingest.KINDS,
        flights=ingest.flights_environments(ctx.conn),
        history=history.status(ctx.conn, env["project_id"] if env else ctx.project["id"]),
        dbt=_dbt_choices(ctx.conn),
        status_code=status,
    )


def _dbt_choices(conn: Conn) -> dict[str, Any]:
    """The instance's dbt and the versions a dbt version picker offers: those installed and those pinned."""
    instance = conn.execute("select dbt_version from instance").fetchone()
    assert instance is not None
    found = {r["version"] for r in dbt_versions.installs(conn) if r["status"] == "installed"}
    found |= set(dbt_versions.pinned(conn))
    if instance["dbt_version"]:
        found.add(instance["dbt_version"])
    return {
        "instance": instance["dbt_version"],
        "versions": sorted(found, key=dbt_versions.version_key, reverse=True),
    }


def saved(conn: Conn, env: dict[str, Any], project_id: int) -> None:
    """After an environment is saved: keep a flights environment's share and the semantic layer's, and make ready
    plans out of date."""
    ingest.ensure_managed_share(conn, env)
    # A pinned dbt is installed ahead of the environment's first run.
    if env.get("kind") == "dbt" and env.get("dbt_version"):
        dbt_versions.want(conn, env["dbt_version"])
    semantic.ensure_share(conn, project_id)
    for pid in history.ensure_shares(conn, project_id):
        reconcile.supersede(conn, pid)
    # A dbt environment reading from another project's flights environment changes that project's grants.
    for flights in ingest.all_read(conn, {**env, "project_id": project_id}):
        reconcile.supersede(conn, flights["project_id"])


def _resolve_connection(
    ctx: Ctx, form: dict[str, str], values: dict[str, Any], errs: dict[str, str], kind: str
) -> dict[str, Any] | None:
    """The connection the form picks, or the details of a new one to add. Problems go into `errs`.

    A local environment has none: each developer connects with their own token.
    """
    if kind == "local":
        values["connection_id"] = None
        return {"id": None}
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
        " c.name as connection_name, c.organization, c.username, s.hint as token_hint,"
        " s.created_at as token_set_at"
        " from environments e join projects p on p.id = e.project_id"
        " left join connections c on c.id = e.connection_id"
        " left join secrets s on s.id = c.token_secret_id where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


@legacy.get("")
def current_environments(ctx: Operator) -> Response:
    """The Environments tab, for the project picked in the nav."""
    if ctx.project is None:
        return ctx.render("environments/list.html", environments=[], ref_kinds=REF_KINDS, plan=None)
    return ctx.render("environments/list.html", **project_environments(ctx, ctx.project["id"]))


@legacy.get("/{rest:path}", include_in_schema=False)
def old_environment_paths(ctx: Admin, rest: str = "") -> Response:
    if ctx.project is None:
        return RedirectResponse("/admin/projects/new", status_code=303)
    query = f"?{ctx.request.url.query}" if ctx.request.url.query else ""
    target = f"{ctx.environments_path()}/{rest}" if rest in ("new", "reconcile") else "/environments"
    return RedirectResponse(target + query, status_code=303)


def project_environments(ctx: Ctx, project_id: int) -> dict[str, Any]:
    """What the Environments tab shows of a project's environments."""
    envs = ctx.conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, c.name as connection_name, c.username,"
        " c.token_secret_id is not null as has_token, p.slug as project_slug"
        " from environments e left join connections c on c.id = e.connection_id"
        " join projects p on p.id = e.project_id"
        " where e.project_id = %s order by e.production desc, e.kind = 'flights' desc, e.kind = 'guides', e.kind = 'dives', e.kind = 'local', e.name",
        (project_id,),
    ).fetchall()
    for env in envs:
        env["reads"] = ingest.all_read(ctx.conn, env)
        env["databases"] = (
            list(dict.fromkeys(t["database"] for t in ingest.targets(ctx.conn, env["id"])))
            if env["kind"] == "local"
            else [env["target_database"]]
        )
    return {"environments": envs, "ref_kinds": REF_KINDS, "plan": reconcile.latest_plan(ctx.conn, project_id)}


@router.get("")
def list_environments(project: str, ctx: Operator) -> Response:
    current = ctx.use_project(project)
    return ctx.render("environments/list.html", **project_environments(ctx, current["id"]))


@router.get("/new")
def new_environment(project: str, ctx: Admin) -> Response:
    ctx.use_project(project)
    kind = ctx.request.query_params.get("kind", "dbt")
    defaults = {
        "kind": kind if kind in ingest.KINDS else "dbt",
        "ref_kind": "branch",
        "ref_name": "main",
        "flights_dir": "flights",
        "guides_dir": "guides",
        "dives_dir": "dives",
        "threads": 4,
        "targets": local.new_targets(ctx.conn, ctx.project["id"]) if ctx.project else [],
        **FLIGHT_DEFAULTS,
        "sources": ingest.new_sources(ctx.conn, ctx.project["id"]) if ctx.project else [],
        "flight_config": [],
        "profile_name": local.project_profile(ctx.conn, ctx.project["id"]) if ctx.project else None,
    }
    if defaults["kind"] == "local":
        defaults.update(name="Local Development", slug="local")
    # A project's first dbt environment is its production until another is marked.
    defaults["production"] = production_of(ctx.conn, ctx.project["id"]) is None if ctx.project else False
    return _form_page(ctx, None, defaults, {})


@router.post("/profile")
def fill_in_profile(
    project: str,
    ctx: Admin,
    profile: Annotated[str, Form()] = "",
    profile_name: Annotated[str, Form()] = "",
    threads: Annotated[str, Form()] = "",
) -> Response:
    """A local environment's fields filled in from a profiles.yml, to look over and save. Nothing is saved here."""
    current = ctx.use_project(project)
    try:
        values = local.read_profile(ctx.conn, current["id"], profile, profile_name.strip())
    except local.ProfileError as e:
        # Beside what was pasted, which stays to be corrected.
        return PlainTextResponse(
            html.escape(str(e)), 422, {"HX-Retarget": "#profile-error", "HX-Reswap": "innerHTML"}
        )
    values["threads"] = values["threads"] or threads
    problems = check_targets(values["targets"], flights_namer(ctx.conn, current["id"]))
    return ctx.render(
        "environments/_profile_filled.html",
        env=None,
        values=values,
        notes=values["notes"],
        errors={"targets": " ".join(problems)} if problems else {},
        flights=ingest.flights_environments(ctx.conn),
        history=history.status(ctx.conn, current["id"]),
    )


@router.post("")
async def create_environment(project: str, ctx: Admin) -> Response:
    current = ctx.use_project(project)
    data = await ctx.request.form()
    form = {k: str(v) for k, v in data.items()}
    kind = form.get("kind", "dbt")
    values, errs = validate(form, kind if kind in ingest.KINDS else "dbt")
    values["kind"] = kind
    if kind not in ingest.KINDS:
        errs["kind"] = "Choose what this environment is for."
    read_targets(data, ctx.conn, values, kind, current["id"], errs)
    read_sources(data, ctx.conn, values, kind, current["id"], errs)
    read_flight_config(data, values, kind, errs)
    picked = _resolve_connection(ctx, form, values, errs, kind)
    env = None
    if not errs and picked is not None:
        try:
            with ctx.conn.transaction():
                connection_id = _connection_id(ctx, picked, form, errs)
                if connection_id is not None or kind == "local":
                    take_production(ctx.conn, current["id"], None, values["production"])
                    columns = (*SAVED, "kind", "project_id", "connection_id")
                    env = ctx.conn.execute(
                        f"insert into environments ({', '.join(columns)})"
                        f" values ({', '.join(['%s'] * len(columns))}) returning *",
                        [*(values[k] for k in SAVED), kind, current["id"], connection_id],
                    ).fetchone()
                    assert env is not None
                    if kind == "local":
                        local.save_targets(ctx.conn, env["id"], values["targets"])
                    assert ctx.user is not None
                    save_sources(ctx.conn, env, values["sources"], ctx.user["id"])
                    saved(ctx.conn, env, env["project_id"])
                    save_flight_config(ctx.conn, env, values["flight_config"], ctx.user["id"])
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
        {
            **{k: v for k, v in values.items() if k not in ("sources", "flight_config", "targets")},
            **({"targets": [t["name"] for t in values["targets"]]} if kind == "local" else {}),
            "kind": kind,
            "project_id": current["id"],
        },
    )
    # A new dbt or flights environment owns a database that reconcile creates.
    prompt = "?reconcile=1" if kind in ("dbt", "flights") else ""
    return RedirectResponse(ctx.env_path(project, env["slug"]) + prompt, status_code=303)


def _reconcile_project(ctx: Ctx, env: dict[str, Any]) -> str | None:
    """The project whose plan to offer, after a save that MotherDuck has to catch up with. A local environment's
    grants are on its flights environment's share, so they're in that project's plan."""
    if not ctx.request.query_params.get("reconcile") or not ctx.can("admin"):
        return None
    flights = ingest.all_read(ctx.conn, env) if env["kind"] == "local" else []
    return flights[0]["project_slug"] if flights else env["project_slug"]


@scoped.get("/{slug}")
def show_environment(project: str, slug: str, ctx: Operator, target: str | None = None) -> Response:
    env = _load(ctx.conn, project, slug)
    jobs = ctx.conn.execute(
        "select j.*, d.name as defer_name,"
        " (select status::text from runs r where r.job_id = j.id order by r.id desc limit 1) as last_status"
        " from jobs j left join environments d on d.id = j.defer_environment_id"
        " where j.environment_id = %s order by j.name",
        (env["id"],),
    ).fetchall()
    recent = ctx.conn.execute(
        "select r.id, r.kind, r.status::text as status, r.queued_at, r.started_at, r.finished_at, r.git_sha,"
        " (select array_to_string(s.args, ' ') from run_steps s where s.run_id = r.id"
        " order by s.args[1] = 'deps', s.position limit 1)"
        " as first_step,"
        " j.name as job_name, p.repo_url from runs r left join jobs j on j.id = r.job_id"
        " join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " where r.environment_id = %s order by r.id desc limit 10",
        (env["id"],),
    ).fetchall()
    assert ctx.user is not None
    profile = local.build(ctx.conn, env, target) if env["kind"] == "local" else None
    dives_here = routes_dives.environment_dives(ctx.conn, env["id"]) if env["kind"] == "dives" else []
    return ctx.render(
        "environments/detail.html",
        tab="overview",
        reconcile_project=_reconcile_project(ctx, env),
        env=env,
        profile=profile,
        create=personal_tokens.creation(ctx.conn, ctx.user["id"], profile["databases"], env)
        if profile
        else None,
        jobs=jobs,
        recent_runs=recent,
        recent_tasks=routes_tasks.recent(ctx.conn, env["id"]),
        env_flights=routes_flights.environment_flights(ctx.conn, env["id"])
        if env["kind"] == "flights"
        else [],
        env_guides=routes_guides.environment_guides(ctx.conn, env["id"]) if env["kind"] == "guides" else [],
        env_dives=dives_here,
        dive_shares=routes_dives.share_states(
            ctx.conn, env["project_id"], [{"path": d["path"], **u} for d in dives_here for u in d["unshared"]]
        ),
        share_env=env,
        here=ctx.request.url.path,
    )


@scoped.post("/{slug}/refresh-docs")
def refresh_docs(project: str, slug: str, ctx: Operator) -> Response:
    """Queue a docs refresh of a dbt environment; a refresh or a run already waiting there will do instead."""
    env = _load(ctx.conn, project, slug)
    if env["kind"] != "dbt":
        raise NotFound()
    assert ctx.user is not None
    what, number = tasks.refresh_docs(ctx.conn, env["id"], "manual", ctx.user["id"])
    return RedirectResponse(f"/{what}s/{number}", status_code=303)


@scoped.get("/{slug}/settings")
def edit_environment(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    values = {
        **env,
        "connection_id": str(env["connection_id"]),
        "targets": ingest.targets(ctx.conn, env["id"]),
        "sources": ingest.sources(ctx.conn, env["id"]),
        "flight_config": flight_config(ctx.conn, env["id"]),
    }
    return _form_page(ctx, env, values, {})


@scoped.get("/{slug}/settings/databases")
def edit_databases(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    if env["kind"] in ingest.PUBLISHING:
        raise NotFound()
    return ctx.render(
        "environments/databases.html",
        env=env,
        tab="databases",
        owned=reconcile.owned(ctx.conn, env) if env["kind"] != "local" else None,
        developers=ingest.developers(ctx.conn, env["id"]),
        grantee_types=reconcile.GRANTEE_TYPES,
        error=None,
        form={},
    )


@scoped.get("/{slug}/settings/alerts")
def edit_alerts(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    return ctx.render(
        "environments/alerts.html",
        env=env,
        tab="alerts",
        recipients=recipients_for(ctx.conn, environment_id=env["id"]),
        project_recipients=recipients_for(ctx.conn, project_id=env["project_id"]),
        recipients_url=f"{ctx.env_path(project, slug)}/recipients",
    )


@scoped.post("/{slug}")
async def update_environment(project: str, slug: str, ctx: Admin) -> Response:
    env = _load(ctx.conn, project, slug)
    data = await ctx.request.form()
    form = {k: str(v) for k, v in data.items()}
    # What an environment is for, and its slug, are fixed when it's created: too much is named after the slug.
    values, errs = validate({**form, "slug": env["slug"]}, env["kind"])
    read_targets(data, ctx.conn, values, env["kind"], env["project_id"], errs)
    read_sources(data, ctx.conn, values, env["kind"], env["project_id"], errs)
    read_flight_config(data, values, env["kind"], errs)
    picked = _resolve_connection(ctx, form, values, errs, env["kind"])
    before = ingest.all_read(ctx.conn, env)
    before_history = ingest.reads_history(ctx.conn, env)
    targets_changed = sources_changed = False
    if not errs and picked is not None:
        try:
            with ctx.conn.transaction():
                connection_id = _connection_id(ctx, picked, form, errs)
                if connection_id is not None or env["kind"] == "local":
                    take_production(ctx.conn, env["project_id"], env["id"], values["production"])
                    ctx.conn.execute(
                        f"update environments set {', '.join(f'{k} = %s' for k in SAVED)},"
                        " connection_id = %s, updated_at = now() where id = %s",
                        [*(values[k] for k in SAVED), connection_id, env["id"]],
                    )
                    values["connection_id"] = connection_id
                    if env["kind"] == "local":
                        targets_changed = local.save_targets(ctx.conn, env["id"], values["targets"])
                    assert ctx.user is not None
                    sources_changed = save_sources(
                        ctx.conn, {**env, **values}, values["sources"], ctx.user["id"]
                    )
                    saved(ctx.conn, {**env, **values}, env["project_id"])
                    # Deployed flights carry their config, so a change goes out with a deploy. So does a new
                    # database, or key for it, since every flight's config names it.
                    database_moved = env["kind"] == "flights" and any(
                        env[k] != values[k] for k in ("target_database", "flight_database_key")
                    )
                    if (
                        save_flight_config(
                            ctx.conn, {**env, **values}, values["flight_config"], ctx.user["id"]
                        )
                        or database_moved
                    ) and (
                        ctx.conn.execute(
                            "select 1 from flights where environment_id = %s", (env["id"],)
                        ).fetchone()
                    ):
                        operations.deploy_flights(ctx.conn, env["id"], "manual", ctx.user["id"])
                    for flights in before:
                        reconcile.supersede(ctx.conn, flights["project_id"])
        except errors.UniqueViolation:
            errs["slug"] = "Another environment in this project uses this slug."
    if errs:
        return _form_page(ctx, env, values, errs, 422)
    assert ctx.user is not None
    changed = {k: {"from": env[k], "to": values[k]} for k in (*SAVED, "connection_id") if env[k] != values[k]}
    if changed:
        audit.record(ctx.conn, ctx.user["id"], "environment.update", "environment", values["slug"], changed)
    if targets_changed:
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "environment.targets",
            "environment",
            values["slug"],
            {"targets": [t["name"] for t in values["targets"]]},
        )
    # What it reads decides the grants of the shares it reads.
    reads_changed = {f["id"] for f in ingest.all_read(ctx.conn, env)} != {f["id"] for f in before} or (
        ingest.reads_history(ctx.conn, env) != before_history
    )
    if env["kind"] == "local":
        prompted = reads_changed
    else:
        prompted = env["kind"] not in ingest.PUBLISHING and (
            any(k in changed for k in RECONCILED) or sources_changed
        )
    prompt = "?reconcile=1" if prompted else ""
    return RedirectResponse(f"{ctx.env_path(project, values['slug'])}/settings{prompt}", status_code=303)


@scoped.post("/{slug}/delete")
def delete_environment(project: str, slug: str, ctx: Admin, confirm: Annotated[str, Form()] = "") -> Response:
    env = _load(ctx.conn, project, slug)
    if confirm != slug:
        return RedirectResponse(f"{ctx.env_path(project, slug)}/settings", status_code=303)
    assert ctx.user is not None
    remove(ctx.conn, env, ctx.user["id"])
    return RedirectResponse(ctx.environments_path(project), status_code=303)


def remove(conn: Conn, env: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None) -> None:
    """Delete an environment, from the UI or the API. Removes Duckbuild's record only: databases, shares, flights,
    guides and dives in MotherDuck are left alone. The connection stays: other environments may use it."""
    conn.execute("delete from environments where id = %s", (env["id"],))
    # A reader of run history fewer may leave its kept share unneeded.
    for pid in history.ensure_shares(conn, env["project_id"]):
        reconcile.supersede(conn, pid)
    operations.record(conn, actor_id, "environment.delete", "environment", env["slug"], {}, via)


# A local environment: the profile developers download, and the MotherDuck users and roles they have.


def _local_environment(ctx: Ctx, project: str, slug: str) -> dict[str, Any]:
    env = _load(ctx.conn, project, slug)
    if env["kind"] != "local":
        raise NotFound()
    return env


@scoped.get("/{slug}/profiles.yml")
def download_profile(project: str, slug: str, ctx: Operator, target: str | None = None) -> Response:
    """The developer's profiles.yml, with the default target they chose. It holds no secret."""
    env = _local_environment(ctx, project, slug)
    profile = local.build(ctx.conn, env, target)
    return PlainTextResponse(
        profile["file"],
        media_type="application/yaml",
        headers={
            "Content-Disposition": 'attachment; filename="profiles.yml"',
            "Cache-Control": "no-store",
        },
    )


def _create_database(ctx: Ctx, env: dict[str, Any]) -> Response:
    assert ctx.user is not None
    databases = local.build(ctx.conn, env)["databases"]
    return ctx.render(
        "environments/_create_database.html",
        env=env,
        several=len(databases) > 1,
        create=personal_tokens.creation(ctx.conn, ctx.user["id"], databases, env),
    )


@scoped.get("/{slug}/create-database")
def database_creation(project: str, slug: str, ctx: Operator) -> Response:
    return _create_database(ctx, _local_environment(ctx, project, slug))


@scoped.post("/{slug}/create-database")
def create_database(project: str, slug: str, ctx: Operator, token: Annotated[int, Form()]) -> Response:
    """Create the databases a local environment's targets build into, in the person's own MotherDuck account."""
    env = _local_environment(ctx, project, slug)
    assert ctx.user is not None
    databases = local.build(ctx.conn, env)["databases"]
    if not databases or not personal_tokens.create_databases(ctx.conn, ctx.user["id"], token, databases, env):
        raise NotFound()
    if ctx.request.headers.get("HX-Request"):
        return _create_database(ctx, env)
    return RedirectResponse(ctx.env_path(project, env["slug"]), status_code=303)


def _developers_partial(
    ctx: Ctx, env: dict[str, Any], error: str | None = None, form=None, prompt: bool = False
) -> Response:
    reads = ingest.all_read(ctx.conn, env) if prompt else []
    return ctx.render(
        "environments/_developers.html",
        reconcile_project=reads[0]["project_slug"] if reads else env["project_slug"] if prompt else None,
        env=env,
        developers=ingest.developers(ctx.conn, env["id"]),
        grantee_types=reconcile.GRANTEE_TYPES,
        error=error,
        form=form or {},
        status_code=422 if error else 200,
    )


def _developers_changed(ctx: Ctx, env: dict[str, Any]) -> None:
    """The grants of the shares it reads changed, so the projects that keep them need a fresh plan."""
    for flights in ingest.all_read(ctx.conn, env):
        reconcile.supersede(ctx.conn, flights["project_id"])
    if ingest.reads_history(ctx.conn, env):
        reconcile.supersede(ctx.conn, env["project_id"])


@scoped.post("/{slug}/developers")
def add_developer(
    project: str,
    slug: str,
    ctx: Admin,
    grantee_type: Annotated[str, Form()],
    grantee: Annotated[str, Form()],
) -> Response:
    env = _local_environment(ctx, project, slug)
    grantee = grantee.strip()
    form = {"grantee_type": grantee_type, "grantee": grantee}
    if grantee_type not in reconcile.GRANTEE_TYPES or not reconcile.GRANTEE.match(grantee):
        return _developers_partial(ctx, env, "Choose user or role, and give its MotherDuck name.", form)
    row = ctx.conn.execute(
        "insert into environment_developers (environment_id, grantee_type, grantee) values (%s, %s, %s)"
        " on conflict do nothing returning id",
        (env["id"], grantee_type, grantee),
    ).fetchone()
    if row is None:
        return _developers_partial(ctx, env, f"The {grantee_type} {grantee} is already listed.", form)
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.add_developer", "environment", slug, form)
    _developers_changed(ctx, env)
    return _developers_partial(ctx, env, prompt=True)


@scoped.post("/{slug}/developers/{developer_id}/delete")
def remove_developer(project: str, slug: str, developer_id: int, ctx: Admin) -> Response:
    env = _local_environment(ctx, project, slug)
    row = ctx.conn.execute(
        "delete from environment_developers where id = %s and environment_id = %s returning grantee_type, grantee",
        (developer_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], "environment.remove_developer", "environment", slug, row)
    _developers_changed(ctx, env)
    return _developers_partial(ctx, env, prompt=True)
