"""How dbt environments read what a flights environment's flights write.

A flights environment deploys and runs flights, and owns the database they write to, e.g. `ingest`. It names
what dbt sources call that database, e.g. `database: ingest`, and Duck Wrangler keeps a share of it. Every dbt environment that reads from the flights environment gets
the share granted to its service account (by reconcile) and attached under the sources' name (in its dbt profile),
so nobody types those grants or attachments. A dbt environment reads from its project's flights environment when
there is exactly one, unless it names another, which may be in another project, or turns reading off.
"""

from typing import Any

from duck_wrangler.db import Conn

KINDS = {"dbt": "dbt", "flights": "Flights"}

FLIGHTS = (
    "select e.id, e.slug, e.name, e.project_id, e.connection_id, e.target_database, e.source_name,"
    " c.service_account, p.slug as project_slug, p.name as project_name,"
    " (select s.name from environment_shares s where s.environment_id = e.id and s.managed"
    "  and s.removed_at is null order by s.id desc limit 1) as share_name"
    " from environments e join connections c on c.id = e.connection_id join projects p on p.id = e.project_id"
    " where e.kind = 'flights'"
)


def flights_environments(conn: Conn) -> list[dict[str, Any]]:
    """Every flights environment, in any project: what a dbt environment can choose to read from."""
    return conn.execute(FLIGHTS + " order by lower(p.name), lower(e.name)").fetchall()


def flights_environment(conn: Conn, env_id: int) -> dict[str, Any] | None:
    """One flights environment with its project and the name of the share kept of its database."""
    return conn.execute(FLIGHTS + " and e.id = %s", (env_id,)).fetchone()


def reads_from(conn: Conn, env: dict[str, Any]) -> dict[str, Any] | None:
    """The flights environment a dbt environment reads from, or None."""
    if env.get("kind", "dbt") != "dbt" or env.get("reads_nothing"):
        return None
    if env.get("reads_from_id"):
        return flights_environment(conn, env["reads_from_id"])
    found = conn.execute(FLIGHTS + " and e.project_id = %s", (env["project_id"],)).fetchall()
    return found[0] if len(found) == 1 else None


def readers(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The dbt environments, in any project, that read from a flights environment."""
    return conn.execute(
        "select e.id, e.name, e.slug, e.connection_id, c.service_account, p.slug as project_slug,"
        " p.name as project_name"
        " from environments e join connections c on c.id = e.connection_id join projects p on p.id = e.project_id"
        " where e.kind = 'dbt' and not e.reads_nothing and (e.reads_from_id = %(id)s or (e.reads_from_id is null"
        "  and e.project_id = %(project)s"
        "  and (select count(*) from environments x where x.project_id = %(project)s and x.kind = 'flights') = 1))"
        " order by lower(p.name), lower(e.name)",
        {"id": flights["id"], "project": flights["project_id"]},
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


def derived_grants(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The grants a flights environment's share needs: one per reading service account, with who needs it.

    A reader that runs as the flights environment's own account owns the database already and needs no grant.
    """
    grants: dict[str, dict[str, Any]] = {}
    for reader in (r for f in same_database(conn, flights) for r in readers(conn, f)):
        if reader["connection_id"] == flights["connection_id"]:
            continue
        grant = grants.setdefault(
            reader["service_account"],
            {
                "grantee_type": "user",
                "grantee": reader["service_account"],
                "environments": [],
                "connection_ids": [],
            },
        )
        grant["environments"].append(reader["name"])
        if reader["connection_id"] not in grant["connection_ids"]:
            grant["connection_ids"].append(reader["connection_id"])
    return list(grants.values())


def attachment(conn: Conn, env: dict[str, Any]) -> dict[str, Any] | None:
    """The attachment a dbt environment gets from the flights environment it reads: its share, under the
    name dbt sources use. None if it reads from none."""
    flights = reads_from(conn, env)
    if flights is None or not flights["share_name"]:
        return None
    return {
        "alias": flights["source_name"],
        "source": f"md:{flights['share_name']}",
        "read_only": True,
        "flights": flights,
    }


def run_attachments(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything a run's profile attaches: what was attached by hand, and the raw data it reads.

    An attachment added by hand under the same alias wins, so a person can always override the default.
    """
    manual = conn.execute(
        "select alias, source from environment_attachments where environment_id = %s order by alias",
        (env["id"],),
    ).fetchall()
    derived = attachment(conn, env)
    if derived and not any(a["alias"] == derived["alias"] for a in manual):
        manual.append({k: derived[k] for k in ("alias", "source", "read_only")})
    return sorted(manual, key=lambda a: a["alias"])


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
        "insert into environment_shares (environment_id, name, database_name, managed)"
        " values (%s, %s, %s, true)"
        " on conflict (environment_id, name) do update"
        " set managed = true, removed_at = null, database_name = excluded.database_name",
        (env["id"], env["target_database"], env["target_database"]),
    )
