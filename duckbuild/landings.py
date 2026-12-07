"""Running dbt when flights land: which tables a flight wrote, when a job starts, and what its run builds.

A job watches some of the flights of the flights environment its environment reads raw data from. When one of
them succeeds, the worker publishes the new data to the share's readers and records a landing for each job
watching it. The scheduler starts the job once the landings have settled: after each flight, or once all of
them have landed, and only when no new landing has arrived for the job's wait. The run then narrows its build,
run and test steps to the dbt sources reading the tables those flights wrote, and what's downstream of them.
When it can't tell which tables were written, or which sources read them, it builds everything the job builds.

A job with schedules runs at most once per scheduled time. Each time is a cutoff, with a window before it: inside
the window the job starts once its landings have settled and none of its flights is still running, and, when it
waits for all of them, once each flight scheduled to run in the window has landed since; a flight that isn't, such
as a daily one on another time, doesn't hold it up. At the time itself it starts with whatever has landed since its
last run, or skips the time if nothing has.
"""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from duckbuild import runs, schedules
from duckbuild.db import Conn
from duckbuild.flights import events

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


def record(conn: Conn, flight_run_id: int) -> int:
    """Record a successful flight run as landed for each enabled job watching its flight. Returns how many."""
    rows = conn.execute(
        "insert into flight_landings (job_id, flight_id, flight_run_id)"
        " select j.id, r.flight_id, r.id from flight_runs r join job_flights w on w.flight_id = r.flight_id"
        " join jobs j on j.id = w.job_id where r.id = %s and j.enabled and j.on_flights_landed is not null"
        " on conflict do nothing returning id",
        (flight_run_id,),
    ).fetchall()
    return len(rows)


def watched(conn: Conn, flight_id: int) -> bool:
    return bool(
        conn.execute(
            "select 1 from job_flights w join jobs j on j.id = w.job_id"
            " where w.flight_id = %s and j.enabled and j.on_flights_landed is not null limit 1",
            (flight_id,),
        ).fetchone()
    )


# Runs whose landings the job's next run picks up again, since they didn't build them. A cancelled run isn't a
# failure: someone chose to stop it.
UNBUILT = "select id from runs where job_id = %(job)s and status in ('failed', 'error', 'blocked')"


def fire_due(conn: Conn, now: datetime) -> int:
    """Start each job whose landings have settled. Returns how many jobs it started or added landings to.

    A job waiting for all its flights starts anyway once its deadline has passed since the first landing, with
    what has landed. Whatever starts also takes in the landings of the job's failed runs, so it rebuilds them.
    """
    handled = 0
    with conn.transaction():
        jobs = conn.execute(
            "select j.id, j.name, j.on_flights_landed, j.landed_wait_minutes, j.landed_deadline_hours,"
            " j.landed_window_minutes,"
            " exists (select 1 from job_schedules s where s.job_id = j.id) as paced,"
            " (select s.id from job_schedules s where s.job_id = j.id and s.enabled and not j.schedules_paused"
            "   and s.next_run_at is not null order by s.next_run_at limit 1) as cutoff_schedule,"
            " (select max(l.landed_at) from flight_landings l where l.job_id = j.id and l.run_id is null)"
            "   as last_landed,"
            " (select min(l.landed_at) from flight_landings l where l.job_id = j.id and l.run_id is null)"
            "   as first_landed,"
            " array(select distinct l.flight_id from flight_landings l where l.job_id = j.id and l.run_id is null)"
            "   as landed,"
            " (select count(*) from job_flights w where w.job_id = j.id) as watching"
            " from jobs j where j.enabled and j.on_flights_landed is not null"
            " and exists (select 1 from flight_landings l where l.job_id = j.id and l.run_id is null)"
            " order by j.id for update of j skip locked"
        ).fetchall()
        for job in jobs:
            if (now - job["last_landed"]).total_seconds() < job["landed_wait_minutes"] * 60:
                continue  # Another landing may follow; wait for things to settle.
            cutoff = None
            if job["paced"]:
                # Only inside the window before the next scheduled time, once every flight it waits for is in.
                # The time itself is the scheduler's (see fire_cutoff).
                if job["cutoff_schedule"] is None:
                    continue
                cutoff = conn.execute(
                    "select * from job_schedules where id = %s", (job["cutoff_schedule"],)
                ).fetchone()
                assert cutoff is not None
                if now < cutoff["next_run_at"] - timedelta(minutes=job["landed_window_minutes"]):
                    continue
                if running(conn, job["id"]) or (
                    job["on_flights_landed"] == "all"
                    and due(conn, job["id"], cutoff["next_run_at"], job["landed_window_minutes"])
                ):
                    continue
            missing: list[str] = []
            if (
                not job["paced"]
                and job["on_flights_landed"] == "all"
                and len(job["landed"]) < job["watching"]
            ):
                deadline = job["landed_deadline_hours"]
                if deadline is None or (now - job["first_landed"]).total_seconds() < deadline * 3600:
                    continue
                missing = [
                    r["name"]
                    for r in conn.execute(
                        "select f.name from job_flights w join flights f on f.id = w.flight_id"
                        " where w.job_id = %s and not (f.id = any(%s)) order by f.name",
                        (job["id"], job["landed"]),
                    ).fetchall()
                ]
            names = [
                r["name"]
                for r in conn.execute(
                    "select distinct f.name from flight_landings l join flights f on f.id = l.flight_id"
                    " where l.job_id = %s and l.run_id is null order by f.name",
                    (job["id"],),
                ).fetchall()
            ]
            what = f"{_names(names)} landed"
            if cutoff is not None:
                what += f", within the window before its time at {_fmt(cutoff['next_run_at'])}"
            if missing:
                hours = job["landed_deadline_hours"]
                what += (
                    f"; {_names(missing)} {'has' if len(missing) == 1 else 'have'}n't landed in"
                    f" {hours} hour{'s' if hours != 1 else ''}, so building what has"
                )
            failed = [
                r["run_id"]
                for r in conn.execute(
                    f"select distinct run_id from flight_landings where job_id = %(job)s and run_id in ({UNBUILT})"
                    " order by run_id",
                    {"job": job["id"]},
                ).fetchall()
            ]
            if failed:
                what += f". It also rebuilds what {_names([f'run #{r}' for r in failed])} didn't"
            waiting = conn.execute(
                "select id from runs where job_id = %s and status = 'queued' order by id limit 1",
                (job["id"],),
            ).fetchone()
            run_id = waiting["id"] if waiting else runs.enqueue_job(conn, job["id"], "flights")
            take(conn, job["id"], run_id)
            if cutoff is not None:
                # This time is used: the next landings wait for the next one's window.
                conn.execute(
                    "update job_schedules set next_run_at = %s, last_fired_at = %s where id = %s",
                    (
                        schedules.next_run(cutoff["cron"], cutoff["timezone"], cutoff["next_run_at"]),
                        now,
                        cutoff["id"],
                    ),
                )
            conn.execute(
                "insert into trigger_log (job_id, schedule_id, kind, outcome, reason, run_id)"
                " values (%s, %s, 'flights', %s, %s, %s)",
                (
                    job["id"],
                    cutoff["id"] if cutoff is not None else None,
                    "skipped" if waiting else "queued",
                    f"{what}. Run #{run_id} hasn't started yet, so it builds these too."
                    if waiting
                    else f"{what}.",
                    run_id,
                ),
            )
            handled += 1
    return handled


def running(conn: Conn, job_id: int) -> list[str]:
    """The flights a job watches that are starting or running now."""
    return [
        r["name"]
        for r in conn.execute(
            "select distinct f.name from job_flights w join flights f on f.id = w.flight_id"
            " join flight_runs r on r.flight_id = f.id"
            " where w.job_id = %s and r.status in ('requested', 'pending', 'running') order by f.name",
            (job_id,),
        ).fetchall()
    ]


def due(conn: Conn, job_id: int, cutoff: datetime, window_minutes: int) -> list[str]:
    """The flights a job watches that are scheduled to run in the window before a cutoff and haven't landed since
    the first such time. A Duckbuild schedule's times in a blackout window don't count, since it won't start then."""
    start = cutoff - timedelta(minutes=window_minutes)
    first: dict[int, tuple[str, datetime]] = {}
    for s in conn.execute(
        "select s.flight_id, f.name, s.cron, s.timezone, s.in_motherduck from job_flights w"
        " join flights f on f.id = w.flight_id join flight_schedules s on s.flight_id = f.id"
        " where w.job_id = %s and s.enabled",
        (job_id,),
    ).fetchall():
        blackouts = (
            []
            if s["in_motherduck"]
            else [
                schedules.Blackout(**b)
                for b in conn.execute(
                    "select timezone, days::text as days, starts_at, ends_at from flight_blackouts"
                    " where flight_id = %s",
                    (s["flight_id"],),
                ).fetchall()
            ]
        )
        moment = start - timedelta(seconds=1)
        while (
            moment := schedules.next_run(s["cron"], s["timezone"], moment)
        ) is not None and moment < cutoff:
            if not any(b.covers(moment) for b in blackouts):
                if s["flight_id"] not in first or moment < first[s["flight_id"]][1]:
                    first[s["flight_id"]] = (s["name"], moment)
                break
    return sorted(
        name
        for flight_id, (name, since) in first.items()
        if not conn.execute(
            "select 1 from flight_landings where job_id = %s and flight_id = %s and landed_at >= %s limit 1",
            (job_id, flight_id, since),
        ).fetchone()
    )


def fire_cutoff(conn: Conn, job: dict[str, Any], due_at: datetime) -> tuple[str, str, int | None]:
    """A flights landed job's scheduled time: it runs with whatever has landed since its last run, even if some
    of its flights haven't landed or are still running, and skips the time if nothing has. Returns the outcome,
    the reason and the run. The flights it went without are those still running or scheduled to run in the window
    and not yet landed, so a flight that wasn't due, such as a daily one on another time, isn't named."""
    landed = [
        r["name"]
        for r in conn.execute(
            "select distinct f.name from flight_landings l join flights f on f.id = l.flight_id"
            f" where l.job_id = %(job)s and (l.run_id is null or l.run_id in ({UNBUILT})) order by f.name",
            {"job": job["id"]},
        ).fetchall()
    ]
    if not landed:
        return "skipped", "Nothing has landed since its last run, so there's nothing new to build.", None
    window = conn.execute("select landed_window_minutes from jobs where id = %s", (job["id"],)).fetchone()
    assert window is not None
    without = sorted(
        (set(running(conn, job["id"])) | set(due(conn, job["id"], due_at, window["landed_window_minutes"])))
        - set(landed)
    )
    reason = f"Its time at {_fmt(due_at)} came: {_names(landed)} landed"
    if without:
        reason += f"; building without {_names(without)}, which {'has' if len(without) == 1 else 'have'}n't landed yet"
    run_id = runs.enqueue_job(conn, job["id"], "flights")
    take(conn, job["id"], run_id)
    return "queued", reason + ".", run_id


def _fmt(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def take(conn: Conn, job_id: int, run_id: int) -> list[str]:
    """Give a run the job's landings still to build: new ones, and those of its failed runs. Returns the flights
    they came from."""
    rows = conn.execute(
        "update flight_landings l set run_id = %(run)s from flights f"
        f" where f.id = l.flight_id and l.job_id = %(job)s and (l.run_id is null or l.run_id in ({UNBUILT}))"
        " returning f.name, l.flight_run_id",
        {"run": run_id, "job": job_id},
    ).fetchall()
    if rows:
        # Kept with the run, so its page says what it took in even after a failure moves them on.
        conn.execute(
            "insert into run_landings (run_id, flight_run_id) select %s, unnest(%s::bigint[]) on conflict do nothing",
            (run_id, [r["flight_run_id"] for r in rows]),
        )
    return sorted({r["name"] for r in rows})


def for_run(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """What a run took in for its page: each flight with its runs, and how the run chose what to build from them.
    None when it took in no landings."""
    rows = conn.execute(
        "select f.name, e.slug as environment_slug, p.slug as project_slug, r.id as flight_run_id, r.run_number"
        " from run_landings l join flight_runs r on r.id = l.flight_run_id join flights f on f.id = r.flight_id"
        " join environments e on e.id = f.environment_id join projects p on p.id = e.project_id where l.run_id = %s order by f.name, r.run_number, r.id",
        (run_id,),
    ).fetchall()
    if not rows:
        return None
    flights: dict[str, dict[str, Any]] = {}
    for r in rows:
        flight = flights.setdefault(
            r["name"],
            {
                "name": r["name"],
                "environment_slug": r["environment_slug"],
                "project_slug": r["project_slug"],
                "runs": [],
            },
        )
        flight["runs"].append({"id": r["flight_run_id"], "number": r["run_number"]})
    run = conn.execute(
        "select trigger, landed_scope, landed_sources, landed_empty from runs where id = %s", (run_id,)
    ).fetchone()
    return {
        "flights": list(flights.values()),
        "narrowed": run["trigger"] == "flights",
        "scope": run["landed_scope"],
        "sources": run["landed_sources"] or [],
        "empty": run["landed_empty"] or [],
    }


def _names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


# What the run builds


def landed_tables(
    conn: Conn, run_id: int
) -> tuple[list[str], list[str] | None, dict[str, Any] | None, list[str]]:
    """The flights that landed for a run, the tables they loaded rows into (None if any run's are unknown), the
    flights environment they came from, and the tables they wrote that got no rows in any of them."""
    rows = conn.execute(
        "select f.name, r.wrote, r.empty, e.target_database, e.source_name from flight_landings l"
        " join flight_runs r on r.id = l.flight_run_id join flights f on f.id = l.flight_id"
        " join environments e on e.id = f.environment_id where l.run_id = %s order by f.name",
        (run_id,),
    ).fetchall()
    if not rows:
        return [], None, None, []
    names = sorted({r["name"] for r in rows})
    source = {"database": rows[0]["target_database"], "alias": rows[0]["source_name"]}
    if any(r["wrote"] is None for r in rows):
        return names, None, source, []
    # A table counts once any of the runs loaded rows into it.
    wrote = {t for r in rows for t in r["wrote"]}
    loaded = {t for r in rows for t in set(r["wrote"]) - set(r["empty"] or [])}
    return names, sorted(loaded), source, sorted(wrote - loaded)


def state_run(conn: Conn, job_id: int) -> int | None:
    """The build whose manifest says which sources read a table: the latest successful one in the job's environment,
    else in the one it defers to."""
    state = conn.execute(
        "select s.run_id from environment_state s join jobs j on j.id = %s"
        " where s.environment_id in (j.environment_id, j.defer_environment_id)"
        " order by s.environment_id = j.environment_id desc limit 1",
        (job_id,),
    ).fetchone()
    return state["run_id"] if state else None


def selectors(manifest: Path, tables: list[str], database: str, alias: str) -> list[str] | None:
    """dbt selectors for the sources that read these tables, and everything downstream of them.

    dbt sources name the flights' database by the alias it's attached under, so a table in `database` is the
    source whose database is `alias`, with the same schema and identifier. None if there's no manifest to read.
    """
    try:
        nodes = json.loads(manifest.read_text()).get("sources", {})
    except OSError, ValueError:
        return None
    by_table = {}
    for source in nodes.values():
        key = ".".join(str(source.get(k) or "").lower() for k in ("database", "schema", "identifier"))
        by_table.setdefault(key, []).append(f"source:{source['source_name']}.{source['name']}+")
    found: set[str] = set()
    for table in tables:
        _, schema, name = table.split(".", 2)
        found.update(by_table.get(f"{alias.lower()}.{schema}.{name}", []))
        # A source may also name the database itself rather than the alias.
        if alias.lower() != database.lower():
            found.update(by_table.get(f"{database.lower()}.{schema}.{name}", []))
    return sorted(found)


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
