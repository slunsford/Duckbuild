"""Local development: the profiles.yml developers download, generated from a local environment.

Developers build on their own machines with the dbt CLI, each connecting with their own MotherDuck token. A local
environment describes that setup: a database name, the targets built from it, a schema, threads, the flights
environment it reads raw data from, and attachments added by hand. The profile is generated on each download from
the current settings, so a renamed alias or a new flights environment reaches developers the next time they
download it.

A MotherDuck database belongs to the account that made it, and names are unique only within an account, so every
developer builds into a database of the same name without clashing. Whose it is follows from the token they
connect with, so the file needs nothing about the person and is the same for everyone. It never holds a token:
DuckDB reads MOTHERDUCK_TOKEN from the developer's environment.

Shares are attached by URL (md:_share/<name>/<id>), which reconcile reads from the account that owns them, since a
developer's account hasn't attached them.
"""

from datetime import datetime
from typing import Any

import yaml

from duck_wrangler import ingest
from duck_wrangler.db import Conn
from duck_wrangler.reconcile import quote
from duck_wrangler.worker.profiles import output

TOKEN_VARIABLE = "MOTHERDUCK_TOKEN"
PROFILE_PATH = "~/.dbt/profiles.yml"
DEFAULT_TARGETS = {"md_target": "md", "file_target": "local", "default_target": "md"}


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def deployed_versions(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """The dbt version each of the project's dbt environments uses: its pin, else what its latest run used."""
    return conn.execute(
        "select e.name, coalesce(e.dbt_version, r.dbt_version) as version, e.dbt_version is not null as pinned"
        " from environments e left join lateral (select dbt_version from runs where environment_id = e.id"
        "   and dbt_version is not null order by id desc limit 1) r on true"
        " where e.project_id = %s and e.kind = 'dbt' order by lower(e.name)",
        (project_id,),
    ).fetchall()


def _share_url(conn: Conn, name: str) -> str | None:
    """The URL of the one recorded share by this name, if exactly one has been read. Names repeat across accounts,
    so a name two accounts use can't be told apart."""
    urls = {
        r["url"]
        for r in conn.execute(
            "select url from environment_shares where name = %s and removed_at is null and url is not null",
            (name,),
        )
    }
    return urls.pop() if len(urls) == 1 else None


def attachments(conn: Conn, env: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """What a developer's profile attaches, by share URL where one is known, and notes on any that aren't."""
    notes: list[str] = []
    out: list[dict[str, Any]] = []
    derived = ingest.attachment(conn, env)
    for a in conn.execute(
        "select alias, source from environment_attachments where environment_id = %s order by alias",
        (env["id"],),
    ).fetchall():
        source = a["source"]
        if not source.startswith("md:_share/"):
            # md:<name> names a database or share in the account that reads it. A developer's account won't
            # have a service account's share attached, so use its URL when reconcile has read one.
            url = _share_url(conn, source[3:])
            if url:
                source = url
            else:
                notes.append(
                    f"{a['alias']} attaches {source}, which works only if your own account has a database or"
                    " share by that name."
                )
        out.append({"alias": a["alias"], "source": source})
    if derived and not any(a["alias"] == derived["alias"] for a in out):
        if derived["url"]:
            source = derived["url"]
        else:
            source = derived["source"]
            flights = derived["flights"]
            notes.append(
                f"The URL of {flights['name']}'s share {flights['share_name']} isn't known yet, so {derived['alias']}"
                f" attaches {source}. Run a reconcile check on {flights['project_name']} to read it, then"
                " download the profile again."
            )
        out.append({"alias": derived["alias"], "source": source, "read_only": True})
    return sorted(out, key=lambda a: a["alias"]), notes


def changed_at(conn: Conn, env: dict[str, Any]) -> datetime:
    """When the settings the profile is built from last changed: the environment's own, or the flights
    environment it reads."""
    flights = ingest.reads_from(conn, env)
    times = [env["updated_at"]]
    if flights:
        row = conn.execute(
            "select e.updated_at, max(s.created_at) as share_at from environments e"
            " left join environment_shares s on s.environment_id = e.id and s.managed and s.removed_at is null"
            " where e.id = %s group by e.id",
            (flights["id"],),
        ).fetchone()
        if row:
            times += [t for t in (row["updated_at"], row["share_at"]) if t]
    return max(times)


def build(conn: Conn, env: dict[str, Any]) -> dict[str, Any]:
    """Everything the download and its setup steps need: the whole file, the profile's entry alone for merging
    into an existing profiles.yml, and the steps around it."""
    project = conn.execute(
        "select slug, name, dbt_profile from projects where id = %s", (env["project_id"],)
    ).fetchone()
    assert project is not None
    name = project["dbt_profile"] or project["slug"]
    links, notes = attachments(conn, env)
    database = env["target_database"]
    targets: list[dict[str, Any]] = []
    if env["md_target"]:
        targets.append(
            {
                "name": env["md_target"],
                "path": f"md:{database}",
                "where": f"the {database} database in your MotherDuck account",
                "default": env["default_target"] == "md",
            }
        )
    if env["file_target"]:
        targets.append(
            {
                "name": env["file_target"],
                "path": f"{database}.duckdb",
                "where": f"a DuckDB file on your machine, {database}.duckdb, still reading shares from MotherDuck",
                "default": env["default_target"] == "file",
            }
        )
    default = next(t["name"] for t in targets if t["default"])
    entry = {
        name: {
            "target": default,
            "outputs": {
                t["name"]: output(t["path"], env.get("dbt_schema"), env["threads"], links) for t in targets
            },
        }
    }
    entry_yaml = yaml.safe_dump(entry, sort_keys=False)
    changed = changed_at(conn, env)
    header = (
        f"# dbt profile for {_one_line(project['name'])}, from Duck Wrangler's {_one_line(env['name'])}"
        " local environment.\n"
        f"# Built from settings last changed {changed:%Y-%m-%d %H:%M %Z}. Download it again when they change.\n"
        f"# It holds no token: DuckDB reads {TOKEN_VARIABLE} from your environment.\n"
    )
    return {
        "profile_name": name,
        "profile_known": project["dbt_profile"] is not None,
        "file": header + entry_yaml,
        "entry": entry_yaml,
        "path": PROFILE_PATH,
        "token_variable": TOKEN_VARIABLE,
        "targets": targets,
        "default_target": default,
        "create_database": f"create database if not exists {quote(database)};" if env["md_target"] else None,
        "file_target": bool(env["file_target"]),
        "dbt_version": env["dbt_version"],
        "deployed": deployed_versions(conn, env["project_id"]),
        "attachments": links,
        "notes": notes,
        "changed_at": changed,
    }


def environments(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """A project's local environments, for anyone signed in to download a profile from."""
    return conn.execute(
        "select e.*, p.slug as project_slug, p.name as project_name from environments e"
        " join projects p on p.id = e.project_id where e.project_id = %s and e.kind = 'local'"
        " order by lower(e.name)",
        (project_id,),
    ).fetchall()
