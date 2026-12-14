"""Building what flights loaded: which tables a flight wrote, and what a scheduled job's run builds from them.

A scheduled job can build only what landed. When a flight whose raw database the job's environment reads succeeds, the
worker notes the tables it wrote and publishes the new data to the share's readers: the flight run has landed. Each
scheduled run of the job takes in the flight runs that landed since its last successful build did, and narrows
its build, run and test steps to the dbt sources reading the tables they loaded, and what's downstream of them. By
default it also builds every source that doesn't come from flights, since nothing says when that
data changed. When it can't tell which tables were written, or which sources read them, it builds everything.
"""

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from duckbuild import ingest
from duckbuild.db import Conn
from duckbuild.flights import events
from duckbuild.steps import HAS_DBT_SQL

log = logging.getLogger(__name__)

# One @flight-run line's effects, e.g. effect=table:ingest.main.orders, quoted or not.
EFFECT = re.compile(r"""(?:^|\s)effect=(?:"([^"]*)"|'([^']*)'|(\S+))""")
NAME_PART = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
NAME = rf"{NAME_PART}(?:\s*\.\s*{NAME_PART}){{0,2}}"
# Statements that write a table, and the table they write. A temporary table never matches.
WRITE = re.compile(
    r"^\s*(?:insert\s+(?:or\s+(?:replace|ignore)\s+)?into"
    r"|create\s+(?:or\s+replace\s+)?table(?:\s+if\s+not\s+exists)?"
    r"|merge\s+into|update|delete\s+from|truncate(?:\s+table)?|copy)"
    rf"\s+({NAME})",
    re.IGNORECASE,
)
# Steps narrowed to what reads the landed tables, unless they choose their own selection.
NARROWED = ("build", "run", "test")
SELECTING = ("--select", "-s", "--models", "-m")


def _parts(name: str) -> list[str]:
    return [p.strip().strip('"').lower() for p in re.findall(NAME_PART, name)]


def qualify(name: str, database: str) -> str:
    """A table as database.schema.table. A shorter name is taken to be in the flights' own database, which is
    where a flight connected to it writes."""
    parts = _parts(name)
    database = database.lower()
    if len(parts) == 3:
        return ".".join(parts)
    if len(parts) == 2:
        return f"{database}.main.{parts[1]}" if parts[0] == database else f"{database}.{parts[0]}.{parts[1]}"
    return f"{database}.main.{parts[0]}"


def effects(log_text: str | None, database: str) -> list[str] | None:
    """The tables a run's @flight-run lines say it wrote, or None when it printed none."""
    found: list[str] = []
    for line in events(log_text):
        for match in EFFECT.finditer(line):
            value = next(g for g in match.groups() if g is not None)
            for effect in value.split(","):
                kind, _, name = effect.strip().partition(":")
                if kind == "table" and name:
                    found.append(qualify(name, database))
    return sorted(set(found)) if found else None


STEP = re.compile(r"^@flight-run\s+\S+\s+(running|ok|failed|skipped)\b")
ROWS = re.compile(r"""(?:^|\s)rows=(?:"([^"]*)"|'([^']*)'|(\S+))""")


def steps(log_text: str | None, database: str) -> list[dict[str, Any]]:
    """Each finished step a run's @flight-run lines report: its status, its rows as printed (None without a count)
    and the tables it names."""
    out: list[dict[str, Any]] = []
    for line in events(log_text):
        step = STEP.match(line)
        if not step or step.group(1) == "running":
            continue
        rows = ROWS.search(line)
        tables: list[str] = []
        for match in EFFECT.finditer(line):
            value = next(g for g in match.groups() if g is not None)
            for effect in value.split(","):
                kind, _, name = effect.strip().partition(":")
                if kind == "table" and name:
                    tables.append(qualify(name, database))
        out.append(
            {
                "status": step.group(1),
                "rows": next(g for g in rows.groups() if g is not None) if rows else None,
                "tables": tables,
            }
        )
    return out


def counts(log_text: str | None, database: str) -> dict[str, int | None]:
    """The rows a run's finished steps say each table got, added up. None when a step names a table without a count,
    since it may have loaded it, or with one that covers several tables and isn't 0."""
    out: dict[str, int | None] = {}
    for step in steps(log_text, database):
        rows = step["rows"]
        if step["status"] == "skipped" or rows == "0":
            count = 0
        elif rows and rows.isdecimal() and len(step["tables"]) == 1:
            count = int(rows)
        else:
            count = None
        for table in step["tables"]:
            so_far = out.get(table, 0)
            out[table] = None if so_far is None or count is None else so_far + count
    return out


def empty(log_text: str | None, database: str) -> list[str]:
    """The tables a run's @flight-run lines say got no rows: each finished step that names one printed rows=0
    or was skipped."""
    return sorted(t for t, count in counts(log_text, database).items() if count == 0)


def as_own(table: str, clone: str, database: str) -> str:
    """A table in a pull request's clone of a database, named as the database's own."""
    prefix = clone.lower() + "."
    return f"{database.lower()}.{table.removeprefix(prefix)}" if table.startswith(prefix) else table


def written(queries: list[str], database: str) -> list[str] | None:
    """The tables a run's queries wrote, or None when none of them recognizably wrote one."""
    found = {qualify(m.group(1), database) for q in queries if (m := WRITE.match(q))}
    return sorted(found) if found else None


def in_database(tables: list[str] | None, database: str) -> list[str] | None:
    """Only the tables in the flights' database: the others aren't in the share dbt reads."""
    if tables is None:
        return None
    prefix = database.lower() + "."
    return [t for t in tables if t.startswith(prefix)]


# Landing


def watched(conn: Conn, flights_environment_id: int, flight_run_id: int | None = None) -> bool:
    """Whether a flight run should land: an enabled job builds what lands in its environment's raw database, or a
    job's run is waiting for it."""
    return bool(
        conn.execute(
            "select 1 from jobs j where j.enabled and j.landed_only and (j.environment_id = %(id)s"
            " or exists (select 1 from environment_sources s where s.environment_id = j.environment_id"
            "   and s.reads_from_id = %(id)s))"
            " union all select 1 from run_flight_runs w join runs r on r.id = w.run_id"
            " where w.flight_run_id = %(run)s and r.status = 'running' limit 1",
            {"id": flights_environment_id, "run": flight_run_id},
        ).fetchone()
    )


def last_success(conn: Conn, job_id: int, before: datetime) -> datetime | None:
    """Up to when the job's latest successful build before `before` took in what landed: what landed since is what's
    new. A build succeeded when the run's dbt steps did, whatever came of its other steps."""
    row = conn.execute(
        "select max(coalesce(r.landed_until, r.started_at)) as at from runs r where r.job_id = %s"
        " and r.pr_number is null and r.started_at < %s and r.finished_at is not null and (r.status = 'success' or"
        f" ({HAS_DBT_SQL} and not exists (select 1 from run_steps s where s.run_id = r.id and s.kind = 'dbt'"
        "   and s.status <> 'success')))",
        (job_id, before),
    ).fetchone()
    return row["at"] if row else None


def _landed(conn: Conn, environment_id: int, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """The flight runs that landed in a window, in the raw databases an environment reads. A run from
    before its flight moved loaded another database, so it isn't one."""
    env = conn.execute("select * from environments where id = %s", (environment_id,)).fetchone()
    read = [f["id"] for f in ingest.all_read(conn, env)] if env else []
    return conn.execute(
        "select r.id, f.name from flight_runs r join flights f on f.id = r.flight_id"
        " where f.environment_id = any(%s) and r.landed_at >= %s and r.landed_at < %s"
        " and (f.raw_since is null or r.created_at >= f.raw_since) order by f.name, r.id",
        (read, since, until),
    ).fetchall()


def anything_landed(conn: Conn, job: dict[str, Any], now: datetime) -> bool:
    """Whether a job that builds what landed has anything to build from flights. Without a successful run to build
    since, everything is new."""
    since = last_success(conn, job["id"], now)
    return since is None or bool(_landed(conn, job["environment_id"], since, now))


def take(conn: Conn, run: dict[str, Any], until: datetime) -> tuple[list[str], datetime | None]:
    """Give a run what landed since its job's last successful build took in what had, up to now. Returns the flights
    it came from and when the window began: None when there's no successful run to build since."""
    since = last_success(conn, run["job_id"], run["started_at"])
    conn.execute("update runs set landed_until = %s where id = %s", (until, run["id"]))
    if since is None:
        return [], None
    rows = _landed(conn, run["environment_id"], since, until)
    if rows:
        conn.execute(
            "insert into run_landings (run_id, flight_run_id) select %s, unnest(%s::bigint[]) on conflict do nothing",
            (run["id"], [r["id"] for r in rows]),
        )
    return sorted({r["name"] for r in rows}), since


def for_run(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """What a run built from flights landing, for its page: each flight with its runs, and how it chose what to
    build. None when it didn't build what landed."""
    run = conn.execute(
        "select landed_scope, landed_sources, other_sources, landed_empty from runs where id = %s", (run_id,)
    ).fetchone()
    if run is None or run["landed_scope"] is None:
        return None
    rows = conn.execute(
        "select r.flight_name as name, f.name as now, e.slug as environment_slug,"
        " p.slug as project_slug, r.id as flight_run_id, r.run_number"
        " from run_landings l join flight_runs r on r.id = l.flight_run_id join projects p on p.id = r.project_id"
        " left join flights f on f.id = r.flight_id left join environments e on e.id = f.environment_id"
        " where l.run_id = %s order by r.flight_name, r.run_number, r.id",
        (run_id,),
    ).fetchall()
    flights: dict[str, dict[str, Any]] = {}
    for r in rows:
        flight = flights.setdefault(
            r["name"],
            {
                "name": r["name"],
                # What it's called now, for its page, or None once it's deleted.
                "now": r["now"],
                "environment_slug": r["environment_slug"],
                "project_slug": r["project_slug"],
                "runs": [],
            },
        )
        flight["runs"].append({"id": r["flight_run_id"], "number": r["run_number"]})
    return {
        "flights": list(flights.values()),
        "scope": run["landed_scope"],
        "sources": run["landed_sources"] or [],
        "other": run["other_sources"] or [],
        "empty": run["landed_empty"] or [],
    }


def names(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# What the run builds


def _loaded(rows: list[dict[str, Any]]) -> tuple[list[str] | None, list[str]]:
    if any(r["wrote"] is None for r in rows):
        return None, []
    # A table counts once any of the runs loaded rows into it.
    wrote = {t for r in rows for t in r["wrote"]}
    loaded = {t for r in rows for t in set(r["wrote"]) - set(r["empty"] or [])}
    return sorted(loaded), sorted(wrote - loaded)


def landed_tables(conn: Conn, run_id: int) -> tuple[list[str] | None, list[str]]:
    """The tables the flight runs a run took in loaded rows into (None if any run's are unknown), and the tables
    they wrote that got no rows in any of them."""
    return _loaded(
        conn.execute(
            "select r.wrote, r.empty from run_landings l join flight_runs r on r.id = l.flight_run_id"
            " where l.run_id = %s",
            (run_id,),
        ).fetchall()
    )


def own_tables(
    conn: Conn, run_id: int, only: list[str] | None = None
) -> tuple[list[str], list[str] | None, list[str]]:
    """The flights a run's own steps ran that landed, and the tables they loaded and left empty, as landed_tables
    has them, counting just those in `only` when it's given. For a pull request's, the flights that loaded the clone it
    reads."""
    clone = conn.execute(
        "select x.name as flight_name, x.wrote, x.empty from runs r"
        " join pull_request_databases d on d.environment_id = r.environment_id and d.pr_number = r.pr_number"
        "   and d.name = r.raw_clone"
        " join pull_request_flight_runs x on x.run_id = d.flights_run_id where r.id = %s",
        (run_id,),
    ).fetchall()
    if clone:
        return sorted({r["flight_name"] for r in clone}), *_loaded(clone)
    rows = conn.execute(
        "select r.flight_name, r.wrote, r.empty from run_flight_runs w join flight_runs r on r.id = w.flight_run_id"
        " where w.run_id = %(run)s and r.status = 'succeeded' and r.landed_at is not null"
        " and (%(only)s::text[] is null or r.flight_name = any(%(only)s))",
        {"run": run_id, "only": only},
    ).fetchall()
    return sorted({r["flight_name"] for r in rows}), *_loaded(rows)


def state_run(conn: Conn, job_id: int) -> int | None:
    (
        """The build whose manifest says which sources read a table: the latest successful one in the job's environment."""
        ""
    )
    state = conn.execute(
        "select s.run_id from environment_state s join jobs j on j.id = %s"
        " where s.environment_id = j.environment_id",
        (job_id,),
    ).fetchone()
    return state["run_id"] if state else None


def selectors(
    manifest: Path, tables: list[str] | None, flights: list[tuple[str, str]]
) -> tuple[list[str], list[str]] | None:
    """dbt selectors for the sources that read these tables (with None, every table flights load), and for the sources
    that don't come from flights at all, each with everything downstream of it. None if there's no manifest to read.

    `flights` are the raw databases with the aliases they're attached under. dbt sources name a
    raw database by its alias, or by the database itself, with the same schema and identifier as the table.
    """
    try:
        nodes = json.loads(manifest.read_text()).get("sources", {})
    except OSError, ValueError:
        return None
    alias_of = {database.lower(): alias.lower() for database, alias in flights}
    from_flights = set(alias_of) | set(alias_of.values())
    by_table: dict[str, list[str]] = {}
    other: set[str] = set()
    raw: set[str] = set()
    for source in nodes.values():
        database = str(source.get("database") or "").lower()
        key = ".".join([database, *(str(source.get(k) or "").lower() for k in ("schema", "identifier"))])
        selector = f"source:{source['source_name']}.{source['name']}+"
        by_table.setdefault(key, []).append(selector)
        (raw if database in from_flights else other).add(selector)
    found: set[str] = raw if tables is None else set()
    for table in tables or []:
        database, schema, name = table.split(".", 2)
        found.update(by_table.get(f"{database}.{schema}.{name}", []))
        if (alias := alias_of.get(database)) and alias != database:
            found.update(by_table.get(f"{alias}.{schema}.{name}", []))
    return sorted(found), sorted(other - found)


def widen(args: list[str], select: list[str]) -> list[str] | None:
    """A step that selects what changed, with `select` as well, or None if it doesn't select by state:modified."""
    for i, arg in enumerate(args):
        flag, equals, value = arg.partition("=")
        if flag not in SELECTING:
            continue
        if equals:
            if "state:modified" in value:
                return [*args[:i], flag, value, *select, *args[i + 1 :]]
            continue
        end = next((j for j in range(i + 1, len(args)) if args[j].startswith("-")), len(args))
        if any("state:modified" in v for v in args[i + 1 : end]):
            return [*args[:end], *select, *args[end:]]
    return None


def narrow(args: list[str], select: list[str]) -> list[str] | None:
    """A step narrowed to `select`, or None if it isn't a build, run or test or already chooses what it selects."""
    if not args or args[0] not in NARROWED or any(a in SELECTING or a.startswith("--select=") for a in args):
        return None
    return [*args, "--select", *select]


def shortened(args: list[str]) -> list[str] | None:
    """A step without the sources it was narrowed to, or None if there's at most one and it's short as it is."""
    if "--select" not in args:
        return None
    end = args.index("--select") + 1
    if len(args) - end < 2 or not all(a.startswith("source:") for a in args[end:]):
        return None
    return [*args[:end], "…"]
