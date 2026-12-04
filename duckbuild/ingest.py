"""How dbt environments read what a flights environment's flights write.

A flights environment deploys and runs flights, and owns the database they write to, e.g. `ingest`. It names
what dbt sources call that database, e.g. `database: ingest`, and Duckbuild keeps a share of it. Every dbt environment that reads from the flights environment gets
the share granted to its service account (by reconcile) and attached under the sources' name (in its dbt profile),
so nobody types those grants or attachments. A dbt environment reads from its project's flights environment when
there is exactly one, unless it names another, which may be in another project, or turns reading off.

A local environment, which describes developers' own setup, reads raw data the same way, but each of its targets
chooses its own: flights environments, other databases and shares, and local files. It has no service account,
so the share is granted instead to the MotherDuck users and roles it names for its developers, and their profile
attaches it by its URL.
"""

from typing import Any

from duckbuild.db import Conn

KINDS = {"dbt": "dbt", "flights": "Flights", "guides": "Guides", "local": "Local"}
# The kinds that choose one flights environment to read raw data from. A local environment's targets each choose.
READING = ("dbt",)

FLIGHTS = (
    "select e.id, e.slug, e.name, e.project_id, e.connection_id, e.target_database, e.source_name,"
    " c.service_account, p.slug as project_slug, p.name as project_name,"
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


def reads_from(conn: Conn, env: dict[str, Any]) -> dict[str, Any] | None:
    """The flights environment a dbt environment reads from, or None."""
    if env.get("kind", "dbt") not in READING or env.get("reads_nothing"):
        return None
    if env.get("reads_from_id"):
        return flights_environment(conn, env["reads_from_id"])
    found = conn.execute(FLIGHTS + " and e.project_id = %s", (env["project_id"],)).fetchall()
    return found[0] if len(found) == 1 else None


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
    """The flights environment a target's source database is, or None."""
    if source["reads"] != "flights":
        return None
    return reads_from(conn, {"project_id": project_id, "reads_from_id": source["reads_from_id"]})


def all_read(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """Every flights environment an environment reads from: at most one, or any its targets do if it's local."""
    if env["kind"] == "local":
        sources = [s for t in targets(conn, env["id"]) for s in t["sources"]]
        found = [source_flights(conn, env["project_id"], s) for s in sources]
    else:
        found = [reads_from(conn, env)]
    return list({f["id"]: f for f in found if f}.values())


def readers(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The dbt and local environments, in any project, that read from a flights environment.

    A local environment has no service account; it lists the developers its share is granted to instead.
    """
    found = conn.execute(
        "select e.id, e.name, e.slug, e.kind, e.connection_id, c.service_account, p.slug as project_slug,"
        " p.name as project_name"
        " from environments e left join connections c on c.id = e.connection_id"
        " join projects p on p.id = e.project_id"
        " where exists (select from (select e.reads_from_id where e.kind = 'dbt' and not e.reads_nothing"
        "   union all select s.reads_from_id from environment_targets t"
        "   join environment_target_sources s on s.target_id = t.id"
        "   where t.environment_id = e.id and s.reads = 'flights') r"
        "  where r.reads_from_id = %(id)s or (r.reads_from_id is null and e.project_id = %(project)s"
        "   and (select count(*) from environments x where x.project_id = %(project)s and x.kind = 'flights') = 1))"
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


def derived_grants(conn: Conn, flights: dict[str, Any]) -> list[dict[str, Any]]:
    """The grants a flights environment's share needs: one per reading service account, and one per developer
    user or role a reading local environment names, each with who needs it.

    A reader that runs as the flights environment's own account owns the database already and needs no grant.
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

    for reader in (r for f in same_database(conn, flights) for r in readers(conn, f)):
        if reader["kind"] == "local":
            for d in reader["developers"]:
                need(d["grantee_type"], d["grantee"], reader["name"], None)
        elif reader["connection_id"] != flights["connection_id"]:
            need("user", reader["service_account"], reader["name"], reader["connection_id"])
    return list(grants.values())


def attachment(conn: Conn, env: dict[str, Any]) -> dict[str, Any] | None:
    """The attachment a dbt environment gets from the flights environment it reads: its share, under
    the name dbt sources use, with the share's URL once reconcile has read it. None if it reads from none."""
    flights = reads_from(conn, env)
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
