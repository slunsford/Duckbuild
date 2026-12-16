"""Reconcile a project with MotherDuck: compare what its environments record with what exists, and plan the changes.

It works like a plan and apply. The worker reads each connection's account (the databases it owns, the shares it
owns and their grants), and `plan` turns the differences into operations: create a database, create a share,
grant, revoke. A person sees the plan and applies it; the worker runs each operation as the service account that
owns the database or share, since only an owner can change its shares.

Nothing is dropped or replaced unless a person ticks it on the plan. Removing a database or share in the UI only
marks it removed, and it shows as a drop waiting for confirmation until then.

The first time an environment's account is read, the databases and shares it already has are recorded rather
than recreated. After that, anything in MotherDuck that no environment records is listed for a person to adopt.

Inside the databases an environment builds with dbt, a table or view its dbt project no longer builds is offered as a drop, which
also waits for a person to tick it. What dbt builds comes from the manifest of the environment's latest successful
run, which lists every node in the project whatever the run selected. Only the schemas that manifest builds into
are looked at, and a table a person chose to keep is never offered again.
"""

import re
from typing import Any

from psycopg.types.json import Jsonb

from duckbuild import audit, history, ingest, semantic
from duckbuild.db import Conn
from duckbuild.runs import NOTIFY_CHANNEL

# The order operations run in: what others depend on first, drops last.
ACTIONS = (
    "create_database",
    "create_share",
    "replace_share",
    "grant",
    "attach",
    "reattach",
    "revoke",
    "drop_relation",
    "drop_share",
    "drop_database",
)
# Operations that destroy something or change it for everyone who attached it: applied only when ticked.
CONFIRM = frozenset({"replace_share", "reattach", "drop_relation", "drop_share", "drop_database"})
ACTIVE = ("requested", "reading", "apply_requested", "applying")
# A plan this old is read again before it can be applied, since MotherDuck may have changed since.
APPLY_WITHIN_MINUTES = 60

ACCESS = ("restricted", "organization", "unrestricted")
VISIBILITY = ("discoverable", "hidden")
UPDATE_MODES = ("automatic", "manual")
GRANTEE_TYPES = ("user", "role")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
GRANTEE = re.compile(r"^[A-Za-z0-9_.@+-]{1,128}$")
ATTACH_BY_NAME = re.compile(r"^md:(?!_share/)([A-Za-z_][A-Za-z0-9_]{0,62})$")


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def share_options(access: str, visibility: str, update_mode: str) -> str:
    return f"(ACCESS {access.upper()}, VISIBILITY {visibility.upper()}, UPDATE {update_mode.upper()})"


def settings_problem(access: str, visibility: str, update_mode: str) -> str | None:
    """MotherDuck's rules for a share's settings, as a sentence, or None if they're allowed."""
    if access not in ACCESS or visibility not in VISIBILITY or update_mode not in UPDATE_MODES:
        return "Choose who can attach it, whether it's listed and how it updates."
    if access == "organization" and visibility != "discoverable":
        return "A share for the whole organization is always discoverable."
    if access == "unrestricted" and visibility != "hidden":
        return "A share anyone with the link can attach is always hidden."
    return None


# Databases no environment records by hand: Duckbuild never targets or drops them, and the plan doesn't offer them
# to adopt. my_db is MotherDuck's own, the account's default database, where a plain `md:` session starts and that
# MotherDuck's UI expects; duckbuild holds the run history Duckbuild copies there (history.py). The environment a
# project copies its history as owns duckbuild without recording it, so it can share it.
PROTECTED_DATABASES = {
    "my_db": "MotherDuck's default database",
    history.DATABASE: "where Duckbuild copies run history",
}


def is_protected(name: str) -> bool:
    return name.lower() in PROTECTED_DATABASES


def protected_problem(name: str) -> str | None:
    """Why a database can't be one an environment owns, or None if it can."""
    if name.lower() == history.DATABASE:
        return f"{name} is where Duckbuild copies run history. Choose this environment for it in the project's settings."
    what = PROTECTED_DATABASES.get(name.lower())
    return f"{name} is {what}, which Duckbuild leaves alone." if what else None


def is_pr_database(name: str, targets: set[str]) -> bool:
    """A database a pull request's CI runs build into: <target database>_pr_<number>."""
    return any(re.fullmatch(re.escape(t) + r"_pr_\d+", name) for t in targets)


# What Postgres records


def load_environments(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """A project's environments with what each owns: its databases, its shares and their grants.

    A raw database's kept share also carries a grant for every other environment that reads it, and for the
    developers of every project that does. An environment that only publishes guides or dives owns nothing, so it
    isn't listed.
    """
    envs = conn.execute(
        "select e.id, e.slug, e.name, e.project_id, e.target_database, e.raw_database,"
        " e.source_name, e.imported_at, e.connection_id,"
        " c.name as connection_name, c.username, c.token_secret_id is not null as has_token,"
        " exists (select 1 from projects p where p.history_environment_id = e.id) as history"
        " from environments e join connections c on c.id = e.connection_id"
        " where e.project_id = %s and num_nonnulls(e.target_database, e.raw_database) > 0 order by lower(e.name), e.id",
        (project_id,),
    ).fetchall()
    for env in envs:
        env["databases"] = conn.execute(
            "select id, name, removed_at is not null as removed from environment_databases"
            " where environment_id = %s order by name",
            (env["id"],),
        ).fetchall()
        env["shares"] = conn.execute(
            "select id, name, database_name as database, access, visibility, update_mode, managed, for_semantic,"
            " for_history, include_pattern, secure_views, removed_at is not null as removed"
            " from environment_shares where environment_id = %s order by name",
            (env["id"],),
        ).fetchall()
        for share in env["shares"]:
            share["grants"] = [
                [r["grantee_type"], r["grantee"]]
                for r in conn.execute(
                    "select grantee_type, grantee from share_grants where share_id = %s"
                    " order by grantee_type, grantee",
                    (share["id"],),
                ).fetchall()
            ]
            share["derived"] = (
                derived_grants(conn, env, share)
                if share["managed"] and not share["removed"] and share["access"] == "restricted"
                else []
            )
        # What an environment's dbt runs attach by name, which its account must have: md:<name> means a database
        # or attached share of that name. Shares given by URL are attached by dbt itself, each run.
        env["attachments"] = (
            [a for a in ingest.run_attachments(conn, env) if ATTACH_BY_NAME.match(a["source"])]
            if env["target_database"]
            else []
        )
        env["kept_relations"] = [
            [r["database_name"], r["schema_name"], r["name"]]
            for r in conn.execute(
                "select database_name, schema_name, name from kept_relations where environment_id = %s",
                (env["id"],),
            ).fetchall()
        ]
    return envs


def claims(conn: Conn, connection_ids: list[int]) -> dict[int, dict[str, set[str]]]:
    """Per connection, every database and share some environment records, in any project.

    A connection can be shared by several projects, so what one project doesn't record may be another's.
    Pull request databases are counted too: CI makes them and cleanup drops them, so they're never adopted.
    """
    out: dict[int, dict[str, set[str]]] = {
        c: {
            "databases": set(),
            "shares": set(),
            "targets": set(),
            "environments": set(),
            "kept_shares": set(),
            "kept_databases": set(),
        }
        for c in connection_ids
    }
    for row in conn.execute(
        "select e.connection_id, e.id, e.target_database, e.raw_database,"
        " exists (select 1 from projects p where p.history_environment_id = e.id) as history"
        " from environments e where e.connection_id = any(%s)"
        " and num_nonnulls(e.target_database, e.raw_database) > 0",
        (connection_ids,),
    ).fetchall():
        c = out[row["connection_id"]]
        own = {d for d in (row["target_database"], row["raw_database"]) if d}
        c["targets"] |= own
        c["databases"] |= own
        c["kept_databases"] |= own
        c["environments"].add(row["id"])
        if row["history"]:
            c["databases"].add(history.DATABASE)
            c["kept_databases"].add(history.DATABASE)
    for row in conn.execute(
        "select e.connection_id, d.name, d.removed_at is null as kept from environment_databases d"
        " join environments e on e.id = d.environment_id where e.connection_id = any(%s)"
        " union all select e.connection_id, d.name, false from pull_request_databases d"
        " join environments e on e.id = d.environment_id where e.connection_id = any(%s)",
        (connection_ids, connection_ids),
    ).fetchall():
        out[row["connection_id"]]["databases"].add(row["name"])
        if row["kept"]:
            out[row["connection_id"]]["kept_databases"].add(row["name"])
    for row in conn.execute(
        "select e.connection_id, s.name, s.removed_at is null as kept from environment_shares s"
        " join environments e on e.id = s.environment_id where e.connection_id = any(%s)",
        (connection_ids,),
    ).fetchall():
        out[row["connection_id"]]["shares"].add(row["name"])
        if row["kept"]:
            out[row["connection_id"]]["kept_shares"].add(row["name"])
    return out


def derived_grants(conn: Conn, env: dict[str, Any], share: dict[str, Any]) -> list[dict[str, Any]]:
    """The grants a kept share needs: its readers' for a raw database's, the semantic layer's for its own."""
    if share.get("for_semantic"):
        return semantic.derived_grants(conn, share)
    if share.get("for_history"):
        return history.derived_grants(conn, share)
    return ingest.derived_grants(conn, env)


# MotherDuck's page for changing a share's access and visibility in place, which keeps its URL. Replacing a share is
# the only way SQL can change them, and that gives it a new URL and drops its grants.
ALTER_URL = "https://app.motherduck.com/shares/{id}/alter"
SHARE_ID = re.compile(r"^md:_share/[^/]+/([0-9a-fA-F-]{36})$")


def alter_url(share_url: str | None) -> str | None:
    """The MotherDuck app's Alter share page for a share, from its URL (md:_share/<name>/<id>)."""
    m = SHARE_ID.match(share_url or "")
    return ALTER_URL.format(id=m[1]) if m else None


def grant_sql(share: str, grantee_type: str, grantee: str) -> str:
    return f"grant read on share {quote(share)} to {grantee_type} {quote(grantee)}"


def share_sql(share: dict[str, Any], replace: bool = False) -> str:
    """CREATE SHARE for a recorded share, with its include pattern and secure views when it's filtered."""
    options = share_options(share["access"], share["visibility"], share["update_mode"])
    if share.get("include_pattern") is not None:
        options = options[:-1] + f", INCLUDE_PATTERN {semantic.pattern_sql(share['include_pattern'])})"
    verb = "create or replace share" if replace else "create share if not exists"
    sql = f"{verb} {quote(share['name'])} from {quote(share['database'])} {options}"
    views = share.get("secure_views") or {}
    if views:
        sql += " with " + ", ".join(semantic.secure_view_sql(t, cols) for t, cols in sorted(views.items()))
    return sql


def owned_databases(env: dict[str, Any]) -> set[str]:
    """The databases an environment owns and keeps: its target and raw databases, every one not removed, and duckbuild
    when its project copies run history as it."""
    owned = {
        env["target_database"],
        env["raw_database"],
        *(d["name"] for d in env["databases"] if not d["removed"]),
    }
    owned.discard(None)
    return owned | {history.DATABASE} if env.get("history") else owned


# Leftover tables and views

# Nodes dbt makes a table or view for. Tests that store failures write to their own audit schema, not looked at.
BUILT = ("model", "seed", "snapshot")


def _relation(node: dict[str, Any]) -> tuple[str, str, str] | None:
    database, schema = node.get("database"), node.get("schema")
    name = node.get("alias") or node.get("identifier") or node.get("name")
    if not (database and schema and name):
        return None
    return (str(database).lower(), str(schema).lower(), str(name).lower())


def manifest_scope(manifest: dict[str, Any], databases: set[str]) -> dict[str, Any]:
    """From a manifest, the schemas to look in for leftovers and every relation the project knows about.

    Only schemas in `databases`, the ones the environment owns, are looked in, so a custom database pointing at
    an attached one is never touched. Sources and disabled nodes count as known, so a table flights write next to
    the models, or a model switched off for now, is never taken for a leftover. Ephemeral models make nothing.
    """
    owned = {d.lower() for d in databases}
    schemas: set[tuple[str, str]] = set()
    known: set[tuple[str, str, str]] = set()
    nodes = list((manifest.get("nodes") or {}).values())
    for node in nodes:
        if node.get("resource_type") not in BUILT:
            continue
        if ((node.get("config") or {}).get("materialized")) == "ephemeral":
            continue
        rel = _relation(node)
        if rel is None:
            continue
        known.add(rel)
        if rel[0] in owned:
            schemas.add(rel[:2])
    others = list((manifest.get("sources") or {}).values())
    for entries in (manifest.get("disabled") or {}).values():
        others.extend(entries if isinstance(entries, list) else [entries])
    for node in others:
        if isinstance(node, dict) and (rel := _relation(node)):
            known.add(rel)
    return {"schemas": sorted(schemas), "known": known}


def leftovers(scope: dict[str, Any], present: list[list[str]]) -> list[list[str]]:
    """The tables and views in MotherDuck, as [database, schema, name, kind], that the manifest doesn't build."""
    out = []
    for database, schema, name, kind in present:
        if (database.lower(), schema.lower(), name.lower()) not in scope["known"]:
            out.append([database, schema, name, kind])
    return sorted(out)


# Planning


def imports(
    envs: list[dict[str, Any]], observed: dict[str, Any], claimed: dict[int, dict[str, set[str]]]
) -> list[dict[str, Any]]:
    """What to record for environments read for the first time, so a hand-built setup is adopted.

    A database is recorded for an environment only when no other environment, in any project, runs as the same
    connection: otherwise whose it is can't be told, and it's listed for a person to adopt. A share is recorded
    for the environment that owns the database it's made from, with its grants. A share recorded before the first
    read, such as a raw database's kept share, takes the settings and grants it already has, so the first
    plan never replaces a share or revokes a grant someone made by hand.
    """
    out: list[dict[str, Any]] = []
    for env in envs:
        seen = observed.get(str(env["connection_id"]))
        if env["imported_at"] is not None or not seen or "error" in seen:
            continue
        claim = claimed[env["connection_id"]]
        databases = owned_databases(env)
        if claim["environments"] == {env["id"]}:
            for name in seen["databases"]:
                if (
                    name not in claim["databases"]
                    and not is_pr_database(name, claim["targets"])
                    and not is_protected(name)
                ):
                    out.append({"environment_id": env["id"], "kind": "database", "name": name})
                    databases.add(name)
        for share in seen["shares"]:
            if share["name"] not in claim["shares"] and share["database"] in databases:
                out.append({"environment_id": env["id"], "kind": "share", **share})
        have = {s["name"]: s for s in seen["shares"]}
        for share in env["shares"]:
            found = have.get(share["name"])
            if share["removed"] or found is None:
                continue
            settings = {k: found[k] for k in ("database", "access", "visibility", "update")}
            mine = {
                "database": share["database"],
                "access": share["access"],
                "visibility": share["visibility"],
                "update": share["update_mode"],
            }
            # A kept share's settings are Duckbuild's: one that differs is replaced, not read back.
            if settings != mine and found["database"] in databases and not share["managed"]:
                out.append(
                    {
                        "environment_id": env["id"],
                        "kind": "share_settings",
                        "share_id": share["id"],
                        "name": share["name"],
                        **settings,
                    }
                )
            readers = {(d["grantee_type"], d["grantee"]) for d in share.get("derived", [])}
            if found["access"] == "restricted":
                for kind, grantee in found["grants"]:
                    # A reader's own grant is Duckbuild's to keep, not one to record as made by hand.
                    if [kind, grantee] not in share["grants"] and (kind, grantee) not in readers:
                        out.append(
                            {
                                "environment_id": env["id"],
                                "share": name,
                                "kind": "grant",
                                "share_id": share["id"],
                                "name": share["name"],
                                "grantee_type": kind,
                                "grantee": grantee,
                            }
                        )
    return out


def plan(
    envs: list[dict[str, Any]], observed: dict[str, Any], claimed: dict[int, dict[str, set[str]]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The operations that make MotherDuck match what's recorded, what differs with no operation, and the
    removed records to forget because what they named is already gone.

    Two environments on one account can keep the same share, when flights of several projects write
    to one database. Their operations are planned once, and a share one of them removed isn't dropped while
    another still keeps it.

    `observed` maps each connection id (as a string, as it's stored in JSON) to what its account has:
    {"databases": [name], "shares": [{name, database, access, visibility, update, grants: [[type, name]]}]},
    or {"error": message} when it couldn't be read. Under "relations" it maps each environment's id to the
    tables and views its manifest no longer builds, {"run_id", "leftover": [[database, schema, name, kind]]}, or
    {"unchecked": reason} when they weren't looked for.
    """
    ops: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    forget: list[dict[str, Any]] = []

    planned: set[tuple[int, tuple[str, ...]]] = set()
    # The databases this plan creates, by connection: an environment on that account reads one by name once the
    # plan has made it, with nothing to attach.
    creating: set[tuple[int, str]] = set()

    def op(env: dict[str, Any], action: str, summary: str, statements: list[str], **record: Any) -> None:
        key = (env["connection_id"], tuple(statements))
        if key in planned:
            return
        planned.add(key)
        if action == "create_database":
            creating.add((env["connection_id"], record["database"]))
        ops.append(
            {
                "action": action,
                "environment_id": env["id"],
                "environment": env["name"],
                "connection_id": env["connection_id"],
                "connection": env["connection_name"],
                "summary": summary,
                "statements": statements,
                "confirm": action in CONFIRM,
                **record,
            }
        )

    reported: set[str] = set()
    for env in envs:
        key = str(env["connection_id"])
        seen = observed.get(key)
        if seen is None:
            continue
        if "error" in seen:
            if key not in reported:
                findings.append(
                    {"kind": "read_error", "connection": env["connection_name"], "detail": seen["error"]}
                )
                reported.add(key)
            continue
        have_databases = set(seen["databases"])
        have_shares = {s["name"]: s for s in seen["shares"]}

        for name in sorted(owned_databases(env)):
            if name not in have_databases:
                op(
                    env,
                    "create_database",
                    f"Create database {name}",
                    [f"create database if not exists {quote(name)}"],
                    database=name,
                )
        for d in env["databases"]:
            if d["removed"]:
                if (
                    d["name"] in have_databases
                    and d["name"] not in claimed[env["connection_id"]]["kept_databases"]
                    and not is_protected(d["name"])
                ):
                    op(
                        env,
                        "drop_database",
                        f"Drop database {d['name']}",
                        [f"drop database {quote(d['name'])}"],
                        record_table="environment_databases",
                        record_id=d["id"],
                    )
                else:
                    forget.append({"table": "environment_databases", "id": d["id"]})

        for share in env["shares"]:
            name = share["name"]
            have = have_shares.get(name)
            if share["removed"]:
                if have and name not in claimed[env["connection_id"]]["kept_shares"]:
                    op(
                        env,
                        "drop_share",
                        f"Drop share {name}",
                        [f"drop share {quote(name)}"],
                        record_table="environment_shares",
                        record_id=share["id"],
                    )
                else:
                    forget.append({"table": "environment_shares", "id": share["id"]})
                continue
            described = f"{share['access']}, {share['visibility']}, {share['update_mode']} updates"
            want_grants: set[tuple[str, str]] = set()
            keep: set[tuple[str, str]] = set()
            if share["access"] == "restricted":
                want_grants = {(t, g) for t, g in share["grants"]}
                covered = reader_grants(share, want_grants, observed)
                want_grants |= {g for g, through in covered.items() if not through}
                # A reader already in a granted role needs no grant of its own, but one it has is left alone.
                keep = {g for g, through in covered.items() if through}
            if have is None:
                op(
                    env,
                    "create_share",
                    f"Create share {name} from {share['database']} ({described})",
                    [share_sql(share)],
                    share=name,
                )
                have_grants: set[tuple[str, str]] = set()
            else:
                changes = [
                    f"{label} {have[field]} → {share[mine]}"
                    for label, field, mine in (
                        ("from", "database", "database"),
                        ("access", "access", "access"),
                        ("visibility", "visibility", "visibility"),
                        ("updates", "update", "update_mode"),
                    )
                    if have[field] != share[mine]
                ]
                if changes:
                    # Access and visibility can be changed in MotherDuck's app without replacing; the rest can't.
                    in_place = all(
                        have[f] == share[m] for f, m in (("database", "database"), ("update", "update_mode"))
                    )
                    op(
                        env,
                        "replace_share",
                        f"Replace share {name}: {', '.join(changes)}",
                        # Restating its filter, which CREATE OR REPLACE would otherwise drop, and its grants, which
                        # it does drop. Granting what a share already has changes nothing.
                        [
                            share_sql(share, replace=True),
                            *(grant_sql(name, k, g) for k, g in sorted(want_grants)),
                        ],
                        share=name,
                        share_id=share["id"],
                        settings={k: have[k] for k in ("database", "access", "visibility", "update")},
                        keepable=_settings_keepable(env, share, have),
                        alter_url=alter_url(have.get("url")) if in_place else None,
                    )
                have_grants = {(t, g) for t, g in have["grants"]}
            if share["access"] != "restricted":
                continue
            for kind, grantee in sorted(want_grants - have_grants):
                op(
                    env,
                    "grant",
                    f"Grant read on {name} to {kind} {grantee}",
                    [grant_sql(name, kind, grantee)],
                    share=name,
                )
            for kind, grantee in sorted(have_grants - want_grants - keep):
                op(
                    env,
                    "revoke",
                    f"Revoke read on {name} from {kind} {grantee}",
                    [f"revoke read on share {quote(name)} from {kind} {quote(grantee)}"],
                    share=name,
                    share_id=share["id"],
                    grantee_type=kind,
                    grantee=grantee,
                    keepable=True,
                )

        checked = (observed.get("relations") or {}).get(str(env["id"]))
        if checked and "unchecked" in checked:
            findings.append(
                {"kind": "relations_unchecked", "environment": env["name"], "detail": checked["unchecked"]}
            )
        elif checked:
            for database, other in checked.get("skipped", []):
                findings.append(
                    {
                        "kind": "relations_unchecked",
                        "environment": env["name"],
                        "detail": f"{other} also owns {database}, so its tables weren't compared.",
                    }
                )
            kept = {tuple(k) for k in env.get("kept_relations", [])}
            for database, schema, rel, kind in checked["leftover"]:
                if (database.lower(), schema.lower(), rel.lower()) in kept:
                    continue
                what = "view" if kind == "view" else "table"
                op(
                    env,
                    "drop_relation",
                    f"Drop {what} {database}.{schema}.{rel}",
                    [f"drop {what} if exists {quote(database)}.{quote(schema)}.{quote(rel)}"],
                    relation={"database": database, "schema": schema, "name": rel, "kind": what},
                    run_id=checked["run_id"],
                )

    # Shares its runs read by name, attached to its account. A read from before attachments were read has no
    # "attached", and isn't judged. This comes after every environment's creates and grants are planned, since an
    # attachment can depend on another environment's.
    for env in envs:
        seen = observed.get(str(env["connection_id"]))
        if not seen or "error" in seen or "attached" not in seen:
            continue
        owned = set(seen["databases"]) | {name for cid, name in creating if cid == env["connection_id"]}
        for a in env.get("attachments", []):
            by_name = ATTACH_BY_NAME.match(a["source"])
            if by_name is None or by_name[1] in owned:
                continue
            name = by_name[1]
            # A share this project keeps on another account is attached from its owner's URL, never another of the
            # same name: two accounts can share databases of one name with this one, and an old account's copy
            # stops updating.
            kept = _kept_share(name, env, envs, observed)
            offered = seen["shared_with_me"].get(name, [])
            if name in seen["attached"]:
                was = seen.get("attached_urls", {}).get(name)
                if kept and kept["url"] and was and was != kept["url"]:
                    op(
                        env,
                        "reattach",
                        f"Attach share {name} from {kept['owner']}'s account in place of the one attached now,"
                        f" which {env['name']}'s runs read as {a['alias']}",
                        [f"detach {quote(name)}", attach_sql(kept["url"], name)],
                        share=name,
                        was=was,
                    )
                continue
            summary = f"Attach share {name}, which {env['name']}'s runs read as {a['alias']}"
            if kept:
                url = kept["url"] if kept["url"] and (kept["reaches"] or kept["url"] in offered) else None
                url = url or _planned_share_url(name, env, envs, observed)
            elif len(offered) > 1:
                findings.append(
                    {
                        "kind": "ambiguous_share",
                        "environment": env["name"],
                        "environment_id": env["id"],
                        "share": name,
                        "detail": f"Its runs read {a['source']} as {a['alias']}, and {len(offered)} shares named"
                        f" {name} are shared with {env['username']} ({', '.join(offered)}). No environment of this"
                        " project keeps one, so it can't tell which to attach: attach one by hand, or read it by"
                        " its URL.",
                    }
                )
                continue
            else:
                url = offered[0] if offered else None
            later = None if url else _share_planned_for(name, env, envs, observed)
            if url:
                op(env, "attach", summary, [attach_sql(url, name)], share=name)
            elif later is not None:
                # The share doesn't exist yet, so neither does its URL: applying reads it from the owner's
                # account once the share is made, which runs first.
                op(
                    env,
                    "attach",
                    summary,
                    [attach_sql(f"<URL of share {name}, once it's created>", name)],
                    share=name,
                    url_from={"connection_id": later, "share": name},
                )
            else:
                findings.append(
                    {
                        "kind": "not_attachable",
                        "environment": env["name"],
                        "environment_id": env["id"],
                        "share": name,
                        "detail": f"Its runs read {a['source']} as {a['alias']}, but {env['username']}"
                        f" has no database or share named {name}, and none is shared with it.",
                    }
                )

    # What a connection has that no environment records. Reported once per connection, with the environments
    # of this project that could adopt it.
    by_connection: dict[int, list[dict[str, Any]]] = {}
    for env in envs:
        by_connection.setdefault(env["connection_id"], []).append(env)
    for connection_id, on_it in by_connection.items():
        seen = observed.get(str(connection_id))
        if not seen or "error" in seen:
            continue
        claim = claimed[connection_id]
        for name in sorted(seen["databases"]):
            if name in claim["databases"] or is_pr_database(name, claim["targets"]) or is_protected(name):
                continue
            findings.append(
                {
                    "kind": "unrecorded_database",
                    "connection_id": connection_id,
                    "connection": on_it[0]["connection_name"],
                    "name": name,
                    "candidates": [{"id": e["id"], "name": e["name"]} for e in on_it],
                }
            )
        for share in sorted(seen["shares"], key=lambda s: s["name"]):
            if share["name"] in claim["shares"]:
                continue
            findings.append(
                {
                    "kind": "unrecorded_share",
                    "connection_id": connection_id,
                    "connection": on_it[0]["connection_name"],
                    "name": share["name"],
                    "share": share,
                    "candidates": [
                        {"id": e["id"], "name": e["name"]}
                        for e in on_it
                        if share["database"] in owned_databases(e)
                    ],
                }
            )

    order = {a: i for i, a in enumerate(ACTIONS)}
    ops.sort(key=lambda o: order[o["action"]])
    for i, o in enumerate(ops, 1):
        o["id"] = i
    return ops, findings, forget


def _settings_keepable(env: dict[str, Any], share: dict[str, Any], have: dict[str, Any]) -> bool:
    """Whether a share's settings as MotherDuck has them can be recorded in place of a replace. A kept share's
    settings are Duckbuild's, it must still be made from a database the environment owns, and only a restricted
    share can keep the grants it records."""
    return (
        not share.get("managed")
        and have["database"] in owned_databases(env)
        and (have["access"] == "restricted" or not share["grants"])
    )


# What a blocked run's page may apply: operations that only add, never drop or replace.
ADDITIVE = frozenset({"create_database", "create_share", "grant", "attach"})


def reads(env: dict[str, Any]) -> set[str]:
    """The shares and databases an environment's runs read by name (md:<name>)."""
    return {m[1] for a in env.get("attachments", []) if (m := ATTACH_BY_NAME.match(a["source"]))}


def fix(plan: dict[str, Any], env: dict[str, Any]) -> dict[str, Any]:
    """What in a plan unblocks an environment's runs: the additive operations on it or on the shares it reads,
    the problems with no operation, and the connections that couldn't be read."""
    names = reads(env)
    ops = [
        o
        for o in plan["operations"]
        if o["action"] in ADDITIVE and (o["environment_id"] == env["id"] or o.get("share") in names)
    ]
    # A share the plan creates or grants has no URL to attach by until then; the run attaches it itself.
    granted = {o.get("share") for o in ops if o["action"] in ("create_share", "grant")}
    findings = [
        f
        for f in plan["findings"]
        if (
            f["kind"] in ("not_attachable", "ambiguous_share")
            and f.get("environment_id") == env["id"]
            and f.get("share") not in granted
        )
        or f["kind"] == "read_error"
    ]
    return {"operations": ops, "findings": findings}


def sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def attach_sql(url: str, name: str) -> str:
    return f"attach {sql_string(url)} as {quote(name)}"


def _reaches(share: dict[str, Any], env: dict[str, Any]) -> bool:
    """Whether a recorded share is open to the environment's account: by a grant, or by its access."""
    if share["access"] != "restricted":
        return True
    grantees = {g for _, g in share["grants"]} | {d.get("grantee") for d in share.get("derived", [])}
    return env["username"] in grantees


def _kept_share(
    name: str, env: dict[str, Any], envs: list[dict[str, Any]], observed: dict[str, Any]
) -> dict[str, Any] | None:
    """A share of this name that one of the project's environments keeps on another account: its owner's name, its
    URL as the owner's account shows it (None when it doesn't exist yet or couldn't be read), and whether it's open to
    the environment's account. None when no environment keeps one."""
    for owner in envs:
        if owner["connection_id"] == env["connection_id"]:
            continue
        for share in owner["shares"]:
            if share["name"] != name or share["removed"]:
                continue
            seen = observed.get(str(owner["connection_id"])) or {}
            url = next((h.get("url") for h in seen.get("shares", []) if h["name"] == name), None)
            return {"owner": owner["name"], "url": url, "reaches": _reaches(share, env)}
    return None


def _share_planned_for(
    name: str, env: dict[str, Any], envs: list[dict[str, Any]], observed: dict[str, Any]
) -> int | None:
    """The connection that will own a share this plan creates and opens to the environment's account, or None.
    Only a share this project's environments keep, on another account: the owner reads its own database."""
    for owner in envs:
        seen = observed.get(str(owner["connection_id"])) or {}
        if "error" in seen or owner["connection_id"] == env["connection_id"]:
            continue
        if any(have["name"] == name for have in seen.get("shares", [])):
            continue
        for share in owner["shares"]:
            if share["name"] == name and not share["removed"] and _reaches(share, env):
                return owner["connection_id"]
    return None


def _planned_share_url(
    name: str, env: dict[str, Any], envs: list[dict[str, Any]], observed: dict[str, Any]
) -> str | None:
    """The URL of a share this plan grants to the environment's account, so it can be attached once it is: the
    grants run first. Only a share this project's environments keep, and only one granted to that account."""
    for owner in envs:
        seen = observed.get(str(owner["connection_id"])) or {}
        if "error" in seen:
            continue
        for share in owner["shares"]:
            if share["name"] != name or share["removed"]:
                continue
            grantees = {g for _, g in share["grants"]} | {d.get("grantee") for d in share.get("derived", [])}
            if env["username"] not in grantees:
                continue
            for have in seen.get("shares", []):
                if have["name"] == name and have.get("url"):
                    return have["url"]
    return None


def owned(conn: Conn, env: dict[str, Any]) -> dict[str, Any]:
    """An environment's databases and shares for its settings page, with ids to edit them by.

    A raw database's kept share also lists the grants its readers get, which aren't edited by hand.
    """
    shares = conn.execute(
        "select *, removed_at is not null as removed from environment_shares"
        " where environment_id = %s order by managed desc, name",
        (env["id"],),
    ).fetchall()
    for share in shares:
        share["grants"] = conn.execute(
            "select id, grantee_type, grantee from share_grants where share_id = %s order by grantee_type, grantee",
            (share["id"],),
        ).fetchall()
        share["derived"] = (
            derived_grants(conn, env, share) if share["managed"] and share["access"] == "restricted" else []
        )
        if share["derived"]:
            # Which readers the last check found already reading through a granted role.
            plan = latest_plan(conn, env["project_id"])
            want = {(g["grantee_type"], g["grantee"]) for g in share["grants"]}
            covered = reader_grants(share, want, plan["observed"] if plan else {})
            for reader in share["derived"]:
                reader["through"] = covered[(reader["grantee_type"], reader["grantee"])]
    return {
        "history": history.is_history_environment(conn, env["id"]),
        "databases": conn.execute(
            "select *, removed_at is not null as removed from environment_databases"
            " where environment_id = %s order by name",
            (env["id"],),
        ).fetchall(),
        "shares": shares,
        "kept_relations": conn.execute(
            "select * from kept_relations where environment_id = %s order by database_name, schema_name, name",
            (env["id"],),
        ).fetchall(),
    }


def latest_plan(conn: Conn, project_id: int) -> dict[str, Any] | None:
    return conn.execute(
        "select r.*, u.display_name as requested_by_name, a.display_name as applied_by_name,"
        " (select number from runs where id = r.run_id) as run_number,"
        " (select slug from projects where id = r.project_id) as project_slug,"
        f" r.read_at < now() - interval '{APPLY_WITHIN_MINUTES} minutes' as expired"
        " from reconcile_plans r left join users u on u.id = r.requested_by"
        " left join users a on a.id = r.applied_by where r.project_id = %s order by r.id desc limit 1",
        (project_id,),
    ).fetchone()


def reader_grants(
    share: dict[str, Any], want: set[tuple[str, str]], observed: dict[str, Any]
) -> dict[tuple[str, str], list[str]]:
    """The grants a kept share's readers need, each with the granted roles that already cover it.

    A reader whose own account is in a role the share is granted to, like a `builder` role every dbt account
    holds, reads the share through that role. Its roles come from reading its account; when they couldn't be
    read, it gets a grant of its own, which is harmless. A project's developers have no account to read,
    so a grant they need is always made, unless it's a role that's granted already.
    """
    roles = {grantee for kind, grantee in want if kind == "role"}
    out: dict[tuple[str, str], list[str]] = {}
    for reader in share.get("derived", []):
        member_of: set[str] = set()
        for connection_id in reader["connection_ids"]:
            member_of |= set(observed.get(str(connection_id), {}).get("roles") or [])
        out[(reader["grantee_type"], reader["grantee"])] = sorted(member_of & roles)
    return out


# Recording


def record_share(conn: Conn, environment_id: int, share: dict[str, Any]) -> int | None:
    """Record a share as MotherDuck has it, with its grants. Returns its id, or None if the name is taken."""
    row = conn.execute(
        "insert into environment_shares (environment_id, name, database_name, access, visibility, update_mode)"
        " values (%s, %s, %s, %s, %s, %s) on conflict (environment_id, name) do nothing returning id",
        (
            environment_id,
            share["name"],
            share["database"],
            share["access"],
            share["visibility"],
            share["update"],
        ),
    ).fetchone()
    if row is None:
        return None
    if share["access"] == "restricted":
        for kind, grantee in share["grants"]:
            conn.execute(
                "insert into share_grants (share_id, grantee_type, grantee) values (%s, %s, %s)"
                " on conflict do nothing",
                (row["id"], kind, grantee),
            )
    return row["id"]


def record_imports(conn: Conn, adopted: list[dict[str, Any]], actor_id: int | None) -> None:
    for item in adopted:
        if item["kind"] == "database":
            conn.execute(
                "insert into environment_databases (environment_id, name) values (%s, %s) on conflict do nothing",
                (item["environment_id"], item["name"]),
            )
        elif item["kind"] == "share":
            record_share(conn, item["environment_id"], item)
        elif item["kind"] == "share_settings":
            conn.execute(
                "update environment_shares set database_name = %s, access = %s, visibility = %s, update_mode = %s"
                " where id = %s",
                (item["database"], item["access"], item["visibility"], item["update"], item["share_id"]),
            )
        else:
            conn.execute(
                "insert into share_grants (share_id, grantee_type, grantee) values (%s, %s, %s)"
                " on conflict do nothing",
                (item["share_id"], item["grantee_type"], item["grantee"]),
            )
        audit.record(
            conn,
            actor_id,
            f"reconcile.import_{item['kind']}",
            "environment",
            item["environment_id"],
            {"name": item["name"]},
        )


def supersede(conn: Conn, project_id: int) -> None:
    """What a ready plan was computed from has changed, so it can no longer be applied."""
    conn.execute(
        "update reconcile_plans set status = 'superseded' where project_id = %s and status = 'ready'",
        (project_id,),
    )


def request(conn: Conn, project_id: int, kind: str, actor_id: int | None) -> int | None:
    """Queue a read of the project's accounts. Returns the plan's id, or None if one is already under way."""
    row = conn.execute(
        "insert into reconcile_plans (project_id, kind, requested_by) values (%s, %s, %s)"
        " on conflict (project_id) where status in ('requested', 'reading', 'apply_requested', 'applying')"
        " do nothing returning id",
        (project_id, kind, actor_id),
    ).fetchone()
    if row is not None:
        conn.execute(f"notify {NOTIFY_CHANNEL}")
    return row["id"] if row else None


def store_plan(
    conn: Conn,
    plan_id: int,
    observed: dict[str, Any],
    adopted: list[dict[str, Any]],
    ops: list[dict[str, Any]],
    findings: list[dict[str, Any]],
) -> None:
    conn.execute(
        "update reconcile_plans set status = 'ready', read_at = now(), observed = %s, imported = %s,"
        " operations = %s, findings = %s where id = %s",
        (Jsonb(observed), Jsonb(adopted), Jsonb(ops), Jsonb(findings), plan_id),
    )


def record_share_urls(conn: Conn, observed: dict[str, Any]) -> None:
    """Remember each recorded share's URL as its owning account showed it.

    A developer's profile attaches a share by its URL, since their own account hasn't attached it, and only the
    owner can read it. Shares are matched by name within the account that owns them, in any project.
    """
    for key, seen in observed.items():
        if not key.isdigit() or "error" in seen:
            continue
        for share in seen.get("shares", []):
            if share.get("url"):
                conn.execute(
                    "update environment_shares s set url = %s from environments e"
                    " where e.id = s.environment_id and e.connection_id = %s and s.name = %s"
                    " and s.url is distinct from %s",
                    (share["url"], int(key), share["name"], share["url"]),
                )


def forget_removed(conn: Conn, forget: list[dict[str, Any]]) -> None:
    """Delete removed records whose database or share is already gone from MotherDuck."""
    for item in forget:
        table = {
            "environment_databases": "environment_databases",
            "environment_shares": "environment_shares",
        }[item["table"]]
        conn.execute(f"delete from {table} where id = %s and removed_at is not null", (item["id"],))
