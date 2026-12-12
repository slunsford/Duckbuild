"""Moving an environment's flights, guides or dives to another environment of its project.

A flight keeps its page, runs and recipients. MotherDuck can't move one between accounts, so the next deploy creates
it in the new environment's account as a new flight, or takes it over again when the account is the same. Until then
it has no MotherDuck flight. The one it leaves is listed in `left_behind_flights`: the worker clears its schedule and
finishes reading its runs, and it's there until a person deletes it.

Guides and dives keep their MotherDuck ids. Only the account that owns one can change or delete it and ownership can't
be handed over, so they move only between environments on the same connection.
"""

from typing import Any

from psycopg import sql

from duckbuild import operations, runs
from duckbuild.db import Conn

FLIGHTS, GUIDES, DIVES = "flights", "guides", "dives"
KINDS = (FLIGHTS, GUIDES, DIVES)
# The step that writes each kind, so a move never happens under a run that is about to.
STEPS = {
    FLIGHTS: ["deploy_flights", "run_flights"],
    GUIDES: ["publish_guides"],
    DIVES: ["publish_dives"],
}


class CantMove(Exception):
    """Why they can't move, as a sentence for the person moving them."""


class SameNames(CantMove):
    """The other environment has flights by the same names, so moving joins their run histories."""

    def __init__(self, names: list[str]):
        super().__init__(f"The other environment already has {', '.join(names)}.")
        self.names = names


def movable(conn: Conn, env_id: int, what: str) -> list[dict[str, Any]]:
    """What a move takes. A flight, guide or dive the repository dropped stays, to be deleted where it is."""
    query = sql.SQL(
        "select *, {title} as label from {table} where environment_id = %s and missing_since is null"
        " and delete_requested_by is null order by lower({title}), id"
    ).format(title=sql.Identifier("name" if what == FLIGHTS else "title"), table=sql.Identifier(what))
    return conn.execute(query, (env_id,)).fetchall()


def destinations(conn: Conn, env: dict[str, Any], what: str) -> list[dict[str, Any]]:
    """The project's other environments that can take them."""
    can = "e.raw_database is not null" if what == FLIGHTS else "e.connection_id = %(connection)s"
    return conn.execute(
        "select e.* from environments e where e.project_id = %(project)s and e.id <> %(id)s and e.kind = 'deployed'"
        f" and {can} order by e.production desc, lower(e.name)",
        {"project": env["project_id"], "id": env["id"], "connection": env["connection_id"]},
    ).fetchall()


def move(
    conn: Conn,
    env: dict[str, Any],
    to: dict[str, Any],
    what: str,
    actor_id: int,
    *,
    join: bool = False,
    via: dict[str, Any] | None = None,
) -> list[str]:
    """Move all of an environment's flights, guides or dives to another. Returns the names of what moved. Call it
    in a transaction. Raises CantMove, or SameNames until `join` says to join those flights' histories."""
    if to["id"] not in {d["id"] for d in destinations(conn, env, what)}:
        raise CantMove("Choose an environment that can take them.")
    # Held until the move commits, so no run is queued for either environment meanwhile.
    conn.execute(
        "select id from environments where id = any(%s) order by id for update", ([env["id"], to["id"]],)
    )
    busy = conn.execute(
        "select r.id from runs r where r.environment_id = any(%s) and r.status in ('queued', 'running')"
        " and exists (select 1 from run_steps s where s.run_id = r.id and s.kind = any(%s)) order by r.id limit 1",
        ([env["id"], to["id"]], STEPS[what]),
    ).fetchone()
    if busy:
        raise CantMove(f"Run #{busy['id']} may still change them. Wait for it to finish, or cancel it.")
    found = movable(conn, env["id"], what)
    if not found:
        raise CantMove(f"{env['name']} has no {what} to move.")
    if what == FLIGHTS:
        _move_flights(conn, env, to, found, actor_id, join)
    else:
        _move_published(conn, to, what, found)
    operations.record(
        conn,
        actor_id,
        f"{what}.move",
        "environment",
        env["slug"],
        {"to": to["slug"], "moved": [f["label"] for f in found]},
        via,
    )
    return [f["label"] for f in found]


def _move_published(conn: Conn, to: dict[str, Any], what: str, found: list[dict[str, Any]]) -> None:
    table = sql.Identifier(what)
    taken = conn.execute(
        sql.SQL("select path from {} where environment_id = %s and path = any(%s) order by path").format(
            table
        ),
        (to["id"], [f["path"] for f in found]),
    ).fetchall()
    if taken:
        raise CantMove(f"{to['name']} already publishes {', '.join(t['path'] for t in taken)}.")
    conn.execute(
        sql.SQL("update {} set environment_id = %s where id = any(%s)").format(table),
        (to["id"], [f["id"] for f in found]),
    )


def _move_flights(
    conn: Conn,
    env: dict[str, Any],
    to: dict[str, Any],
    found: list[dict[str, Any]],
    actor_id: int,
    join: bool,
) -> None:
    going = conn.execute(
        "select distinct f.name from flight_runs r join flights f on f.id = r.flight_id"
        " where r.status in ('requested', 'pending', 'running') and (f.id = any(%s)"
        "  or (f.environment_id = %s and f.name = any(%s))) order by f.name",
        ([f["id"] for f in found], to["id"], [f["name"] for f in found]),
    ).fetchall()
    if going:
        names = ", ".join(g["name"] for g in going)
        raise CantMove(f"{names} {'is' if len(going) == 1 else 'are'} still running.")
    there = {
        f["name"]: f
        for f in conn.execute(
            "select * from flights where environment_id = %s and name = any(%s)",
            (to["id"], [f["name"] for f in found]),
        )
    }
    if there and not join:
        raise SameNames(sorted(there))
    for flight in found:
        other = there.get(flight["name"])
        kept = other["id"] if other else flight["id"]
        if flight["flight_id"] is not None:
            conn.execute(
                "insert into left_behind_flights (project_id, connection_id, name, flight_id, environment_name,"
                " environment_slug, moved_flight_id, older_runs_offset) values (%s, %s, %s, %s, %s, %s, %s, %s)"
                " on conflict (connection_id, flight_id) do update set moved_flight_id = excluded.moved_flight_id,"
                " moved_at = now(), unscheduled_at = null",
                (
                    env["project_id"],
                    env["connection_id"],
                    flight["name"],
                    flight["flight_id"],
                    env["name"],
                    env["slug"],
                    kept,
                    flight["older_runs_offset"],
                ),
            )
        if other:
            _join(conn, flight, other)
        else:
            conn.execute(
                "update flights set environment_id = %s, flight_id = null, version = null, deployed_sha = null,"
                " deployed_at = null, deployed_run_id = null, checked_at = null, older_runs_offset = 0,"
                " motherduck_cron = null, raw_since = now(), override_keys = '{}', delete_error = null,"
                " alert_state = 'ok', failing_since_id = null, remind_to_schedule = false where id = %s",
                (to["id"], flight["id"]),
            )
            conn.execute(
                "update flight_schedules set enabled = false where flight_id = %s",
                (flight["id"],),
            )
        conn.execute(
            "insert into flight_moves (flight_id, from_environment, to_environment, moved_by)"
            " values (%s, %s, %s, %s)",
            (kept, env["name"], to["name"], actor_id),
        )
    # The worker clears the schedules left in the old account.
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")


def _join(conn: Conn, flight: dict[str, Any], other: dict[str, Any]) -> None:
    """Give one flight's runs, moves and recipients to the flight of the same name it meets. That one keeps its own
    schedule and settings."""
    # Runs that loaded the old environment's raw database must not count as landings in this one's.
    conn.execute(
        "update flight_runs set landed_at = null where flight_id = %s and landed_at is not null",
        (flight["id"],),
    )
    conn.execute("update flight_runs set flight_id = %s where flight_id = %s", (other["id"], flight["id"]))
    conn.execute("update flight_moves set flight_id = %s where flight_id = %s", (other["id"], flight["id"]))
    conn.execute(
        "update left_behind_flights set moved_flight_id = %s where moved_flight_id = %s",
        (other["id"], flight["id"]),
    )
    conn.execute(
        "insert into alert_recipients (flight_id, email) select %s, email from alert_recipients"
        " where flight_id = %s on conflict do nothing",
        (other["id"], flight["id"]),
    )
    conn.execute("update alerts set flight_id = %s where flight_id = %s", (other["id"], flight["id"]))
    conn.execute("delete from flights where id = %s", (flight["id"],))


def left_behind(conn: Conn, env: dict[str, Any]) -> list[dict[str, Any]]:
    """The flights moves left in an environment's account: its own, and those of an environment on the same
    connection that has since been deleted."""
    return conn.execute(
        "select l.*, u.display_name as delete_requested_by_name from left_behind_flights l"
        " left join users u on u.id = l.delete_requested_by"
        " where l.project_id = %(project)s and l.connection_id = %(connection)s and (l.environment_slug = %(slug)s"
        "  or not exists (select 1 from environments e where e.project_id = l.project_id"
        "    and e.slug = l.environment_slug)) order by lower(l.name), l.id",
        {"project": env["project_id"], "connection": env["connection_id"], "slug": env["slug"]},
    ).fetchall()


def delete_left_behind(conn: Conn, env: dict[str, Any], left_id: int, actor_id: int) -> bool:
    """Ask the worker to delete a flight a move left behind from MotherDuck."""
    left = next((f for f in left_behind(conn, env) if f["id"] == left_id), None)
    if left is None:
        return False
    conn.execute(
        "update left_behind_flights set delete_requested_by = %s, delete_error = null where id = %s",
        (actor_id, left_id),
    )
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    operations.record(
        conn,
        actor_id,
        "flight.delete",
        "environment",
        env["slug"],
        {"name": left["name"], "flight_id": str(left["flight_id"]), "from": left["environment_name"]},
        None,
    )
    return True
