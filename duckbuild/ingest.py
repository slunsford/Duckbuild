"""How dbt environments read what flights write, their project's run history, and other databases and shares.

A flights environment deploys and runs flights, and owns the database they write to, e.g. `ingest`. It names
what dbt sources call that database, e.g. `database: ingest`, and Duckbuild keeps a share of it.

A dbt environment reads a list of source databases, each attached under the name dbt sources use: any number of
flights environments, in its project or another (each attached under its source name), its project's run history
(as duckbuild), and other MotherDuck databases and shares (each under an alias). A new one starts reading its
project's flights environment, when it has exactly one. Every reading environment gets each flights share
granted to its service account (by reconcile) and attached in its dbt profile, so nobody types those grants or
attachments. An empty list reads nothing.

A local environment, which describes developers' own setup, reads the same way, but each of its targets has its
own list, which can also name local files. It has no service account, so a share is granted instead to the
MotherDuck users and roles it names for its developers, and their profile attaches it by its URL.
"""

from typing import Any

from duckbuild import history
from duckbuild.db import Conn

KINDS = {"dbt": "dbt", "flights": "Flights", "guides": "Guides", "dives": "Dives", "local": "Local"}
# Kinds that only publish to MotherDuck: they own no database, have no jobs, and aren't reconciled.
PUBLISHING = ("guides", "dives")
# The kinds that read a list of source databases of their own. A local environment's targets each have one.
READING = ("dbt",)
# What a source database row reads. Local files only on a developer's machine.
SOURCE_KINDS = ("flights", "history", "database", "file")

FLIGHTS = (
    "select e.id, e.slug, e.name, e.project_id, e.connection_id, e.target_database, e.source_name,"
    " c.username, p.slug as project_slug, p.name as project_name,"
    " (select s.name from environment_shares s where s.environment_id = e.id and s.managed"
    "  and s.removed_at is null order by s.id desc limit 1) as share_name,"
    " (select s.url from environment_shares s where s.environment_id = e.id and s.managed"
    "  and s.removed_at is null order by s.id desc limit 1) as share_url"
    " from environments e join connections c on c.id = e.connection_id join projects p on p.id = e.project_id"
    " where e.kind = 'flights'"
)


def flights_environments(conn: Conn) -> list[dict[str, Any]]:
    """Every flights environment, in any project: what a dbt environment can choose to read from."""
    return conn.execute(FLIGHTS + " order by lower(p.name), lower(e.name)").fetchall()


def flights_environment(conn: Conn, env_id: int) -> dict[str, Any] | None:
    """One flights environment with its project and the name of the share kept of its database."""
    return conn.execute(FLIGHTS + " and e.id = %s", (env_id,)).fetchone()


def project_flights(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """A project's only flights environment, which a new environment starts reading. None if it has several."""
    found = conn.execute(FLIGHTS + " and e.project_id = %s", (project_id,)).fetchall()
    return found[0] if len(found) == 1 else None


def sources(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """A dbt environment's source databases, in order."""
    return conn.execute(
        "select reads, reads_from_id, source, alias from environment_sources where environment_id = %s"
        " order by position",
        (env_id,),
    ).fetchall()


def save_sources(conn: Conn, env_id: int, rows: list[dict[str, Any]]) -> bool:
    """Make a dbt environment's source databases exactly these. Returns whether anything changed."""
    keys = ("reads", "reads_from_id", "source", "alias")
    if sources(conn, env_id) == [{k: r[k] for k in keys} for r in rows]:
        return False
    conn.execute("delete from environment_sources where environment_id = %s", (env_id,))
    for position, r in enumerate(rows):
        conn.execute(
            "insert into environment_sources (environment_id, position, reads, reads_from_id, source, alias)"
            " values (%s, %s, %s, %s, %s, %s)",
            (env_id, position, r["reads"], r["reads_from_id"], r["source"], r["alias"]),
        )
    return True


def new_sources(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """What a new environment, or a new local target, starts reading: its project's flights environment, when it
    has exactly one."""
    own = project_flights(conn, project_id)
    return [{"reads": "flights", "reads_from_id": own["id"], "source": None, "alias": None}] if own else []


def targets(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """A local environment's targets, in order, each with the source databases it reads."""
    found = conn.execute(
        "select id, name, builds_into, database, schema, is_default from environment_targets"
        " where environment_id = %s order by position",
        (env_id,),
    ).fetchall()
    for t in found:
        t["sources"] = conn.execute(
            "select reads, reads_from_id, source, alias from environment_target_sources"
            " where target_id = %s order by position",
            (t.pop("id"),),
        ).fetchall()
    return found


def source_flights(conn: Conn, project_id: int, source: dict[str, Any]) -> dict[str, Any] | None:
    """The flights environment a source database is, or None."""
    if source["reads"] != "flights" or not source["reads_from_id"]:
        return None
    return flights_environment(conn, source["reads_from_id"])


def all_sources(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """Every source database an environment reads: its own list, or all its targets' if it's local."""
    if env["kind"] == "local":
        return [s for t in targets(conn, env["id"]) for s in t["sources"]]
    if env["kind"] in READING:
        return sources(conn, env["id"])
    return []


def all_read(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """Every flights environment an environment reads from, each once."""
    found = [source_flights(conn, env["project_id"], s) for s in all_sources(conn, env)]
    return list({f["id"]: f for f in found if f}.values())


def reads_history(conn: Conn, env: dict[str, Any]) -> bool:
    """Whether an environment, or one of its targets, reads its project's run history."""
    return any(s["reads"] == "history" for s in all_sources(conn, env))


# Readers of a flights environment: a dbt environment's own rows, or a local environment's targets', that name it.
_READS_FLIGHTS = (
    "exists (select from environment_sources s where s.environment_id = e.id and s.reads_from_id = %(id)s"
    " union all select from environment_targets t join environment_target_sources s on s.target_id = t.id"
    " where t.environment_id = e.id and s.reads_from_id = %(id)s)"
)


def readers(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The dbt and local environments, in any project, that read from a flights environment.

    A local environment has no service account; it lists the developers its share is granted to instead.
    """
    found = conn.execute(
        "select e.id, e.name, e.slug, e.kind, e.connection_id, c.username, p.slug as project_slug,"
        " p.name as project_name"
        " from environments e left join connections c on c.id = e.connection_id"
        " join projects p on p.id = e.project_id"
        f" where e.kind in ('dbt', 'local') and {_READS_FLIGHTS}"
        " order by lower(p.name), lower(e.name)",
        {"id": flights["id"], "project": flights["project_id"]},
    ).fetchall()
    for reader in found:
        reader["developers"] = developers(conn, reader["id"]) if reader["kind"] == "local" else []
    return found


def developers(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """The MotherDuck users and roles a local environment's developers have."""
    return conn.execute(
        "select id, grantee_type, grantee from environment_developers where environment_id = %s"
        " order by grantee_type, grantee",
        (env_id,),
    ).fetchall()


def same_database(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The flights environments, in any project, that write to the same database on the same account.

    Several projects can run flights as one connection, into one database or each into its own. Those that share
    a database share its kept share too, so its grants have to cover all their readers.
    """
    return conn.execute(
        FLIGHTS + " and e.connection_id = %s and e.target_database = %s",
        (flights["connection_id"], flights["target_database"]),
    ).fetchall()


def reader_grants(owner_connection_id: int, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The grants a kept share needs for these readers: one per reading service account, and one per developer
    user or role a reading local environment names, each with who needs it.

    A reader that runs as the share's own account owns the database already and needs no grant.
    `connection_ids` are the accounts whose roles can show a grant is already covered; a developer has none.
    """
    grants: dict[tuple[str, str], dict[str, Any]] = {}

    def need(grantee_type: str, grantee: str, environment: str, connection_id: int | None) -> None:
        grant = grants.setdefault(
            (grantee_type, grantee),
            {"grantee_type": grantee_type, "grantee": grantee, "environments": [], "connection_ids": []},
        )
        if environment not in grant["environments"]:
            grant["environments"].append(environment)
        if connection_id is not None and connection_id not in grant["connection_ids"]:
            grant["connection_ids"].append(connection_id)

    for reader in found:
        if reader["kind"] == "local":
            for d in reader["developers"]:
                need(d["grantee_type"], d["grantee"], reader["name"], None)
        elif reader["connection_id"] != owner_connection_id:
            need("user", reader["username"], reader["name"], reader["connection_id"])
    return list(grants.values())


def derived_grants(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The grants a flights environment's share needs, for the readers of every flights environment that writes
    to the same database."""
    found = [r for f in same_database(conn, flights) for r in readers(conn, f)]
    return reader_grants(flights["connection_id"], found)


def resolve(conn: Conn, project_id: int, s: dict[str, Any]) -> dict[str, Any] | None:
    """What a deployed run attaches for one source database, or None if there's nothing to attach: a flights
    environment's share under its source name, run history as duckbuild, or a database or share by its alias."""
    if s["reads"] == "database":
        return {"alias": s["alias"], "source": s["source"]}
    if s["reads"] == "history":
        return history.attachment(conn, project_id)
    flights = source_flights(conn, project_id, s)
    if flights is None or not flights["share_name"]:
        return None
    return {
        "alias": flights["source_name"],
        "source": f"md:{flights['share_name']}",
        "read_only": True,
        "url": flights["share_url"],
        "flights": flights,
    }


def run_attachments(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything a run's profile attaches: each of its source databases, one per alias. A database or share named
    by hand wins over a flights environment or run history under the same alias; the form refuses such a pair, but
    environments from before it read one list can have one."""
    found: dict[str, dict[str, Any]] = {}
    rows = sources(conn, env["id"]) if env.get("kind", "dbt") in READING else []
    for s in sorted(rows, key=lambda r: r["reads"] != "database"):
        a = resolve(conn, env["project_id"], s)
        if a and a["alias"] not in found:
            found[a["alias"]] = {k: a[k] for k in ("alias", "source", "read_only") if k in a}
    return sorted(found.values(), key=lambda a: a["alias"])


def ensure_managed_share(conn: Conn, env: dict[str, Any]) -> None:
    """Keep a share of a flights environment's database, named after it.

    When the database changes, the old share is marked removed, so its drop waits on a person like any other.
    """
    if env["kind"] != "flights":
        return
    conn.execute(
        "update environment_shares set removed_at = now()"
        " where environment_id = %s and managed and removed_at is null and database_name <> %s",
        (env["id"], env["target_database"]),
    )
    conn.execute(
        "insert into environment_shares (environment_id, name, database_name, managed, visibility)"
        " values (%s, %s, %s, true, 'discoverable')"
        " on conflict (environment_id, name) do update"
        " set managed = true, removed_at = null, database_name = excluded.database_name,"
        " access = 'restricted', visibility = 'discoverable', update_mode = 'automatic'",
        (env["id"], env["target_database"], env["target_database"]),
    )
