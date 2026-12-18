"""Local development: the profiles.yml developers download, generated from a project's settings.

Developers build on their own machines with the dbt CLI, each connecting with their own MotherDuck token. A project
describes that setup: its targets, their threads and the name of the profile. Each target builds into its own database and schema, and
reads its own source databases: an environment's raw data, other MotherDuck databases and shares, and local files. Each
is attached under the name dbt sources use, so models run unchanged on any target. The profile is generated on each download from
the current settings, so a renamed alias or new raw data reaches developers the next time they
download it.

A MotherDuck database belongs to the account that made it, and names are unique only within an account, so every
developer builds into a database of the same name without clashing. Whose it is follows from the token they
connect with, so the file needs nothing about the person and is the same for everyone. It never holds a token:
DuckDB reads MOTHERDUCK_TOKEN from the developer's environment.

Shares are attached by URL (md:_share/<name>/<id>), which reconcile reads from the account that owns them, since a
developer's account hasn't attached them.
"""

import re
from datetime import datetime
from typing import Any

import yaml

from duckbuild import branding, history, ingest, operations
from duckbuild.db import Conn
from duckbuild.reconcile import quote, supersede
from duckbuild.worker.profiles import output

TOKEN_VARIABLE = "MOTHERDUCK_TOKEN"
PROFILE_PATH = "~/.dbt/profiles.yml"


def new_targets(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """What a project's targets start as: one in MotherDuck and one in a file, each reading the
    project's only environment with a raw database, if it has just one."""
    new = {"database": "dbt_dev", "schema": None}
    return [
        {
            "name": "md",
            "builds_into": "motherduck",
            "is_default": True,
            **new,
            "sources": ingest.new_sources(conn, project_id),
        },
        {
            "name": "local",
            "builds_into": "file",
            "is_default": False,
            **new,
            "sources": ingest.new_sources(conn, project_id),
        },
    ]


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def project_profile(conn: Conn, project_id: int) -> str | None:
    """The profile name the project's dbt_project.yml gives, once a run has read it."""
    row = conn.execute("select dbt_profile from projects where id = %s", (project_id,)).fetchone()
    return row["dbt_profile"] if row else None


def _read_name(conn: Conn, project_id: int) -> str | None:
    row = conn.execute(
        "select dbt_profile from projects where id = %s and dbt_profile_read_at is not null", (project_id,)
    ).fetchone()
    return row["dbt_profile"] if row else None


def record_profile(conn: Conn, project_id: int, name: str) -> None:
    """Keep the profile name just read from dbt_project.yml, in place of one set by hand, since dbt looks for it."""
    conn.execute(
        "update projects set dbt_profile = %(name)s, dbt_profile_read_at = now(), local_updated_at ="
        " case when dbt_profile is distinct from %(name)s then now() else local_updated_at end where id = %(id)s",
        {"name": name, "id": project_id},
    )


def deployed_versions(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """The dbt version each of the project's environments that run dbt uses: its pin, else what its latest run used."""
    return conn.execute(
        "select e.name, coalesce(e.dbt_version, r.dbt_version) as version, e.dbt_version is not null as pinned,"
        " e.production"
        " from environments e left join lateral (select dbt_version from runs where environment_id = e.id"
        "   and dbt_version is not null order by id desc limit 1) r on true"
        " where e.project_id = %s and e.target_database is not null order by lower(e.name)",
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


def settings(conn: Conn, project_id: int) -> dict[str, Any]:
    """What a project says about local development. Without targets, it isn't set up."""
    row = conn.execute(
        "select dbt_profile as profile_name, local_threads as threads from projects where id = %s",
        (project_id,),
    ).fetchone()
    assert row is not None
    return {**row, "targets": ingest.targets(conn, project_id)}


def save(
    conn: Conn,
    project: dict[str, Any],
    values: dict[str, Any],
    actor_id: int,
    via: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save a project's targets, threads and profile name, from the UI or the API. Returns what changed, with `reads`
    when it's the raw data or run history they read, which decides the grants of their shares."""
    project_id = project["id"]
    before = settings(conn, project_id)
    # Left empty, it's the name dbt_project.yml gives, once a run has read it.
    values = {**values, "profile_name": values["profile_name"] or _read_name(conn, project_id)}
    reads = _reads(conn, project_id)
    changed: dict[str, Any] = {
        k: {"from": before[k], "to": values[k]} for k in ("profile_name", "threads") if before[k] != values[k]
    }
    with conn.transaction():
        if save_targets(conn, project_id, values["targets"]):
            changed["targets"] = [t["name"] for t in values["targets"]]
        if not changed:
            return {}
        conn.execute(
            "update projects set dbt_profile = %s, local_threads = %s, local_updated_at = now() where id = %s",
            (values["profile_name"], values["threads"], project_id),
        )
        operations.record(conn, actor_id, "project.local", "project", project["slug"], changed, via)
        if "targets" in changed and (after := _reads(conn, project_id)) != reads:
            changed["reads"] = True
            grants_changed(conn, project_id, {pid for _, pid in reads ^ after})
    return changed


def _reads(conn: Conn, project_id: int) -> set[tuple[int | str, int]]:
    """The shares a project's targets read, each with the project whose reconcile grants it."""
    read: set[tuple[int | str, int]] = {
        (f["id"], f["project_id"]) for f in ingest.local_read(conn, project_id)
    }
    if any(s["reads"] == "history" for t in ingest.targets(conn, project_id) for s in t["sources"]):
        read.add(("history", project_id))
    return read


def grants_changed(conn: Conn, project_id: int, projects: set[int] | None = None) -> None:
    """After a change to what developers read, or who they are: the projects that keep the shares need a fresh plan."""
    for pid in {pid for _, pid in _reads(conn, project_id)} if projects is None else projects:
        supersede(conn, pid)
    for pid in history.ensure_shares(conn, project_id):
        supersede(conn, pid)


def save_developers(
    conn: Conn,
    project: dict[str, Any],
    wanted: list[tuple[str, str]],
    actor_id: int,
    via: dict[str, Any] | None = None,
) -> bool:
    """Make a project's developers exactly these users and roles. Returns whether anything changed."""
    have = {(d["grantee_type"], d["grantee"]) for d in ingest.developers(conn, project["id"])}
    if have == set(wanted):
        return False
    for kind, name in have - set(wanted):
        conn.execute(
            "delete from local_developers where project_id = %s and grantee_type = %s and grantee = %s",
            (project["id"], kind, name),
        )
    for kind, name in set(wanted) - have:
        conn.execute(
            "insert into local_developers (project_id, grantee_type, grantee) values (%s, %s, %s)",
            (project["id"], kind, name),
        )
    detail = {"developers": [f"{kind} {name}" for kind, name in wanted]}
    operations.record(conn, actor_id, "project.developers", "project", project["slug"], detail, via)
    grants_changed(conn, project["id"])
    return True


def reconcile_project(conn: Conn, project: dict[str, Any]) -> str:
    """The project whose plan to offer after such a change: the first whose raw data developers read."""
    read = ingest.local_read(conn, project["id"])
    return read[0]["project_slug"] if read else project["slug"]


def save_targets(conn: Conn, project_id: int, rows: list[dict[str, Any]]) -> bool:
    """Make a project's targets exactly these. Returns whether anything changed."""
    if ingest.targets(conn, project_id) == rows:
        return False
    conn.execute("delete from local_targets where project_id = %s", (project_id,))
    for position, t in enumerate(rows):
        target = conn.execute(
            "insert into local_targets (project_id, position, name, builds_into, database, schema,"
            " is_default) values (%s, %s, %s, %s, %s, %s, %s) returning id",
            (project_id, position, t["name"], t["builds_into"], t["database"], t["schema"], t["is_default"]),
        ).fetchone()
        assert target is not None
        for place, s in enumerate(t["sources"]):
            conn.execute(
                "insert into local_target_sources (target_id, position, reads, reads_from_id, source, alias)"
                " values (%s, %s, %s, %s, %s, %s)",
                (target["id"], place, s["reads"], s["reads_from_id"], s["source"], s["alias"]),
            )
    return True


# How a source database is written in the API and exports: md: and a database or share, a .duckdb file, a flights
# environment's slug (after its project's, if that's another), or RUN_HISTORY. A slug can't have a space, so
# RUN_HISTORY is never one.
RUN_HISTORY = "run history"


def describe_sources(conn: Conn, project_id: int, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Source database rows as the API and exports give them, each a source and an alias."""
    out = []
    for s in rows:
        source = RUN_HISTORY if s["reads"] == "history" else s["source"]
        if s["reads_from_id"] and (flights := ingest.flights_environment(conn, s["reads_from_id"])):
            elsewhere = flights["project_id"] != project_id
            source = f"{flights['project_slug']}/{flights['slug']}" if elsewhere else flights["slug"]
        out.append({"source": source, "alias": s["alias"]})
    return out


def parse_sources(given: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Source database rows from describe_sources's form. Each that names an environment's raw data has that under
    `flights`, still to be looked up."""

    def text(row: dict[str, Any], key: str) -> str:
        return str(row.get(key) or "").strip()

    out = []
    for s in given:
        source = text(s, "source")
        reads = (
            "database"
            if source.startswith("md:")
            else "file"
            if source.endswith(".duckdb")
            else "history"
            if source == RUN_HISTORY
            else "flights"
        )
        named = reads in ("database", "file")
        out.append(
            {
                "reads": reads,
                "reads_from_id": None,
                "source": source if named else None,
                "alias": (text(s, "alias") or default_alias(source)) if named else None,
                "flights": source if reads == "flights" else "",
            }
        )
    return out


def describe_targets(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """A project's targets as the API and exports give them."""
    return [
        {
            **{k: t[k] for k in ("name", "builds_into", "database", "schema")},
            "default": t["is_default"],
            "source_databases": describe_sources(conn, project_id, t["sources"]),
        }
        for t in ingest.targets(conn, project_id)
    ]


def parse_target(t: dict[str, Any]) -> dict[str, Any]:
    """A target from describe_targets's form."""

    def text(row: dict[str, Any], key: str) -> str:
        return str(row.get(key) or "").strip()

    return {
        "name": text(t, "name"),
        "builds_into": text(t, "builds_into"),
        "database": text(t, "database"),
        "schema": text(t, "schema") or None,
        "is_default": t.get("default") is True,
        "sources": parse_sources(t.get("source_databases") or []),
    }


def default_alias(source: str) -> str:
    """What a database, share or file is attached as when no alias is given: md:lookups and raw/lookups.duckdb are
    both lookups."""
    if source.endswith(".duckdb"):
        name = source.rpartition("/")[2].removesuffix(".duckdb")
    else:
        name = source.strip().removeprefix("md:").removeprefix("_share/").split("/")[0]
    alias = re.sub(r"[^a-z0-9_]", "_", name.lower())
    return f"_{alias}" if alias[:1].isdigit() else alias


class ProfileError(ValueError):
    """Why a profiles.yml can't be used, to show to whoever gave it."""


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, str | int) else ""


def _path(value: Any) -> str:
    """A path from a profile, without anything after a ?, which is where a MotherDuck token can be."""
    path = _text(value)
    if path.startswith("motherduck:"):
        path = "md:" + path.removeprefix("motherduck:")
    return path.partition("?")[0] if path.startswith("md:") else path


def read_profile(conn: Conn, project_id: int, text: str, name: str = "") -> dict[str, Any]:
    """The profile name, threads and targets a profiles.yml gives, to fill in the form, with notes on
    what was left out. `name` picks one of several profiles. The file can hold tokens and passwords, so it isn't kept,
    and messages quote only the names in it."""
    if len(text) > 100_000:
        raise ProfileError("That's too long to be a profiles.yml.")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ProfileError(f"That isn't valid YAML{f': see line {mark.line + 1}' if mark else ''}.") from None
    except ValueError, RecursionError:
        raise ProfileError("That isn't valid YAML.") from None
    profiles = {
        str(k): v
        for k, v in (data.items() if isinstance(data, dict) else ())
        if isinstance(v, dict) and isinstance(v.get("outputs"), dict)
    }
    if not profiles:
        raise ProfileError("There's no profile with outputs in it.")
    known = project_profile(conn, project_id)
    picked = next((n for n in (name, known) if n in profiles), None)
    if picked is None and len(profiles) > 1:
        raise ProfileError(
            f"It has several profiles: {', '.join(profiles)}. Set Profile Name to the one to use."
        )
    picked = picked or next(iter(profiles))
    profile = profiles[picked]
    flights = ingest.flights_environments(conn)
    history_url = history.share_url(conn, project_id) if history.source(conn, project_id) else None
    history_urls = {history_url} if history_url else set()
    notes: list[str] = []
    targets: list[dict[str, Any]] = []
    threads: dict[str, int] = {}
    for key, out in profile["outputs"].items():
        target = str(key)
        if not isinstance(out, dict) or out.get("type") != "duckdb":
            notes.append(f"{target} was left out: it isn't a DuckDB target.")
            continue
        path = _path(out.get("path"))
        in_file = not path.startswith("md:")
        if in_file:
            file = path.rpartition("/")[2]
            database = re.sub(r"\.(duckdb|db)$", "", file) if file != ":memory:" else ""
            if database and path.removeprefix("./") != f"{database}.duckdb":
                notes.append(f"{target} builds into {database}.duckdb, in the folder dbt runs in.")
        else:
            database = path[3:] or _text(out.get("database"))
        if isinstance(out.get("threads"), int) and 1 <= out["threads"] <= 64:
            threads[target] = out["threads"]
        attached = out.get("attach")
        sources = []
        for a in attached if isinstance(attached, list) else []:
            a = a if isinstance(a, dict) else {"path": a}
            source = _path(a.get("path"))
            file = source.endswith(".duckdb") and "://" not in source
            if _text(a.get("type")) not in ("", "duckdb", "motherduck") or not (
                file or source.startswith("md:")
            ):
                notes.append(
                    f"{target}'s {_text(a.get('alias')) or 'unnamed'} source database was left out: it isn't in"
                    " MotherDuck or a .duckdb file."
                )
                continue
            alias = _text(a.get("alias")) or default_alias(source)
            # What an environment's raw data is shared as, under its own name, is that environment.
            found = next(
                (
                    f
                    for f in flights
                    if alias == f["source_name"]
                    and source in (f["share_url"], f["share_name"] and f"md:{f['share_name']}")
                ),
                None,
            )
            # What run history is shared as, attached as duckbuild, is run history.
            if alias == history.DATABASE and source in history_urls:
                sources.append({"reads": "history", "reads_from_id": None, "source": None, "alias": None})
                continue
            sources.append(
                {
                    "reads": "flights" if found else "file" if file else "database",
                    "reads_from_id": found["id"] if found else None,
                    "source": None if found else source,
                    "alias": None if found else alias,
                }
            )
        if others := [
            str(k) for k in out if k not in ("type", "path", "database", "schema", "threads", "attach")
        ]:
            notes.append(f"Left out of {target}: {', '.join(others)}.")
        targets.append(
            {
                "name": target,
                "builds_into": "file" if in_file else "motherduck",
                "database": database,
                "schema": _text(out.get("schema")) or None,
                "is_default": target == _text(profile.get("target")),
                "sources": sources,
            }
        )
    if not targets:
        raise ProfileError(f"{picked} has no DuckDB targets.")
    default = next((t["name"] for t in targets if t["is_default"]), targets[0]["name"])
    used = threads.get(default) or next(iter(threads.values()), None)
    if len(set(threads.values())) > 1:
        notes.append(f"Every target uses {used} threads.")
    if known and known != picked:
        notes.append(f"Profile Name is still {known}, from dbt_project.yml.")
    return {"profile_name": known or picked, "threads": used, "targets": targets, "notes": notes}


def _source(conn: Conn, project_id: int, s: dict[str, Any], notes: list[str]) -> dict[str, Any] | None:
    """What a target attaches for one of its source databases, or None if there's nothing to attach yet."""
    if s["reads"] == "file":
        return {"alias": s["alias"], "source": s["source"], "read_only": True, "flights": None}
    if s["reads"] == "database":
        source = s["source"]
        if not source.startswith("md:_share/"):
            # md:<name> names a database or share in the account that reads it. A developer's account won't have a
            # service account's share attached, so use its URL when reconcile has read one.
            if url := _share_url(conn, source[3:]):
                source = url
            else:
                notes.append(
                    f"{s['alias']} attaches {source}, which works only if your own account has a database or"
                    " share by that name."
                )
        return {"alias": s["alias"], "source": source, "flights": None}
    if s["reads"] == "history":
        found = history.source(conn, project_id)
        if found is None:
            return None
        url = history.share_url(conn, project_id)
        if not url:
            notes.append(
                f"The URL of the share of {found['project_name']}'s run history isn't known yet, so"
                f" {history.DATABASE} attaches md:{history.DATABASE}. Run a reconcile check to read it, then download"
                " the profile again."
            )
        return {
            "alias": history.DATABASE,
            "source": url or f"md:{history.DATABASE}",
            "read_only": True,
            "flights": None,
        }
    flights = ingest.source_flights(conn, project_id, s)
    if flights is None or not flights["share_name"]:
        return None
    source = flights["share_url"]
    if not source:
        source = f"md:{flights['share_name']}"
        notes.append(
            f"The URL of {flights['name']}'s share {flights['share_name']} isn't known yet, so {flights['source_name']}"
            f" attaches {source}. Run a reconcile check on {flights['project_name']} to read it, then"
            " download the profile again."
        )
    return {"alias": flights["source_name"], "source": source, "read_only": True, "flights": flights}


def changed_at(conn: Conn, project: dict[str, Any]) -> datetime:
    """When the settings the profile is built from last changed: the project's own, or those of an environment whose
    raw data its targets read."""
    times = [project["local_updated_at"]]
    for flights in ingest.local_read(conn, project["id"]):
        row = conn.execute(
            "select e.updated_at, max(s.created_at) as share_at from environments e"
            " left join environment_shares s on s.environment_id = e.id and s.managed and s.removed_at is null"
            " where e.id = %s group by e.id",
            (flights["id"],),
        ).fetchone()
        if row:
            times += [t for t in (row["updated_at"], row["share_at"]) if t]
    return max(times)


def build(conn: Conn, project_id: int, target: str | None = None) -> dict[str, Any] | None:
    """Everything the download and its setup steps need: the whole file, the profile's entry alone for merging
    into an existing profiles.yml, and the steps around it. `target` names the default target to use in place of
    the project's own; one it doesn't have is ignored. None if the project has no targets."""
    project = conn.execute(
        "select id, slug, name, dbt_profile, local_threads, local_updated_at from projects where id = %s",
        (project_id,),
    ).fetchone()
    assert project is not None
    rows = ingest.targets(conn, project_id)
    if not rows:
        return None
    known = project["dbt_profile"]
    name = known or project["slug"]
    notes: list[str] = []
    targets: list[dict[str, Any]] = []
    outputs: dict[str, Any] = {}
    for t in rows:
        found = [_source(conn, project_id, s, notes) for s in t["sources"]]
        # One per alias, even if an environment's raw data has since taken a name used here.
        sources = list({s["alias"]: s for s in found if s}.values())
        in_file = t["builds_into"] == "file"
        path = f"{t['database']}.duckdb" if in_file else f"md:{t['database']}"
        outputs[t["name"]] = output(path, t["schema"], project["local_threads"], sources)
        targets.append(
            {
                "name": t["name"],
                "path": path,
                "where": f"a DuckDB file on your machine, {path}"
                if in_file
                else f"the {t['database']} database in your MotherDuck account",
                "default": t["is_default"],
                "sources": sources,
            }
        )
    if any(t["name"] == target for t in targets):
        for t in targets:
            t["default"] = t["name"] == target
    default = next(t["name"] for t in targets if t["default"])
    deployed = deployed_versions(conn, project_id)
    entry_yaml = yaml.safe_dump({name: {"target": default, "outputs": outputs}}, sort_keys=False)
    changed = changed_at(conn, project)
    header = (
        f"# dbt profile for {_one_line(project['name'])}, from {_one_line(branding.instance_name(conn))}.\n"
        f"# Built from settings last changed {changed:%Y-%m-%d %H:%M %Z}. Download it again when they change.\n"
        f"# It holds no token: DuckDB reads {TOKEN_VARIABLE} from your environment.\n"
    )
    databases = list(dict.fromkeys(t["database"] for t in rows if t["builds_into"] == "motherduck"))
    return {
        "profile_name": name,
        "profile_known": known is not None,
        "file": header + entry_yaml,
        "entry": entry_yaml,
        "path": PROFILE_PATH,
        "token_variable": TOKEN_VARIABLE,
        "targets": targets,
        "default_target": default,
        "databases": databases,
        "create_database": "\n".join(f"create database if not exists {_name(d)};" for d in databases) or None,
        "source_files": _source_files(conn, project_id, targets),
        "file_target": any(
            p.endswith(".duckdb") for t in targets for p in (t["path"], *(s["source"] for s in t["sources"]))
        ),
        # What to install: the version production uses, once it's pinned or has run.
        "dbt_version": next((d["version"] for d in deployed if d["production"]), None),
        "deployed": deployed,
        # Two targets can note the same thing.
        "notes": list(dict.fromkeys(notes)),
        "changed_at": changed,
    }


def _name(name: str) -> str:
    """A database's name in SQL for people to read, quoted only if it starts with a digit, say."""
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else quote(name)


def _attached_name(source: str) -> str:
    """What MotherDuck calls a database or share attached without an alias, which a database can't have."""
    return source.removeprefix("md:").removeprefix("_share/").split("/")[0]


def _source_files(conn: Conn, project_id: int, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The local files targets read, each with the SQL that fills it from the MotherDuck data of the same alias: what
    another target attaches, or else the raw database of the project's only environment with one. No SQL if there's neither."""
    sources = [s for t in targets for s in t["sources"]]
    data = {s["alias"]: s["source"] for s in sources if s["source"].startswith("md:")}
    flights = ingest.project_flights(conn, project_id)
    if flights and flights["share_url"]:
        data.setdefault(flights["source_name"], flights["share_url"])
    files = {s["source"]: data.get(s["alias"]) for s in sources if s["source"].endswith(".duckdb")}
    return [
        {
            "path": path,
            "sql": f"attach '{source}';\nattach '{path}' as local_copy;\n"
            f"copy from database {_name(_attached_name(source))} to local_copy;"
            if source
            else None,
        }
        for path, source in files.items()
    ]
