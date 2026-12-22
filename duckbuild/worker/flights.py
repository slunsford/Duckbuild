"""Deploying an environment's flights, checking a pull request's, and following their runs in MotherDuck."""

import contextlib
import hashlib
import json
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duckbuild import (
    alerts,
    audit,
    cadence,
    ci,
    flight_checks,
    flight_starts,
    flights,
    landings,
    runs,
    schedules,
    steps,
)
from duckbuild.db import Conn
from duckbuild.worker import process
from duckbuild.worker.errors import Cancelled, RunError

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

log = logging.getLogger(__name__)

# How often each environment's runs are read. Each read wakes the account's duckling, which Standard and Jumbo bill
# for by the minute, so an idle environment is read only as often as it asks (flight_check_minutes), and around the
# times MotherDuck's schedules start its flights. While one is starting or running it's read every few seconds, since
# the duckling is awake anyway and the sooner its end is seen the sooner it can sleep; while a job keeps the
# connection awake, or a flight's history is still coming in, once a minute.
BUSY_SECONDS = 5.0
AWAKE_SECONDS = 60.0
# How long after a schedule starts a flight its run is looked for: shortly after, and again in case it started late.
SCHEDULED_CHECKS = (30.0, 300.0)
# How many of a flight's newest runs each check reads.
RUNS_READ = 20
# How many of a flight's older runs each check reads, until it has them all.
OLDER_RUNS_READ = 200
# The cron a flight `f` is to have in MotherDuck: its schedule's, unless that's paused or its environment is inactive.
WANTED_CRON = (
    "select s.cron from flight_schedules s where s.flight_id = f.id and s.enabled"
    " and (select w.active from environments w where w.id = f.environment_id)"
)
# How many of its flights a pull request runs at once at most, since they may share a source's limits with each other and with
# production.
PR_AT_ONCE = 3
# How long a step waits for whoever is reading an environment's flight runs to be done.
READ_WAIT_SECONDS = 60.0
# How long a flight run MotherDuck no longer lists, or one past its time limit, is waited for.
UNSEEN_SECONDS = 600.0
# Keeps two workers from following one environment at once.
LOCK_SPACE = 0x0F1167
# The same, for the flights a move left in a connection's account.
LEFT_LOCK_SPACE = 0x0F1168


# Deploying


@dataclass
class Plan:
    """What a deploy does to one flight. how is create (new), again (deployed before, gone from MotherDuck now),
    take_over (the account has one by that name), record (the one this environment deploys) or refused (another
    environment deploys that name). `flight` carries the config it's deployed with."""

    flight: flights.Flight
    how: str
    flight_id: str | None = None
    version: int | None = None
    existing: dict[str, Any] | None = None
    wanted: dict[str, Any] = field(default_factory=dict)
    grant: list[tuple[str, str]] = field(default_factory=list)
    revoke: list[tuple[str, str]] = field(default_factory=list)
    odd: list[str] = field(default_factory=list)
    refused: str | None = None
    # Moved here from another environment and not deployed since, so nothing has tried it on this raw database.
    moved: bool = False

    @property
    def new(self) -> bool:
        return self.how in ("create", "again")

    @property
    def runs(self) -> bool:
        """Whether its code, requirements or config change, so a run should try them."""
        return self.new or self.moved or flights.runs_code(self.wanted)


@dataclass
class Setup:
    sha: str
    found: list[flights.Flight]
    problems: list[str]
    overrides: dict[str, str]
    keys: list[str]


def _setup(
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    log_writer: process.RunLog,
) -> Setup:
    """Read a commit's flights, and give each the config it's deployed with: its own, then the environment's
    overrides, then the database key set to the environment's raw database."""
    if not env["raw_database"]:
        raise RunError(f"{env['name']} has no raw database, so it has no flights.")
    found, problems = flights.scan(checkout, env["flights_dir"])
    overrides = {
        r["name"]: r["value"]
        for r in conn.execute(
            "select name, value from environment_flight_config where environment_id = %s order by name",
            (env["id"],),
        ).fetchall()
    }
    key = env["flight_database_key"]
    overrides.pop(key or "", None)
    for flight in found:
        flight.config = flights.config_for(flight, overrides, key, env["raw_database"])
    if found and (overrides or key):
        # A pull request's runs write to its clone instead; the plan still compares against a deploy's config.
        clone = (
            ci.pr_database(env["raw_database"], run["pr_number"])
            if run["kind"] == "job" and run["pr_number"]
            else None
        )
        named = [*overrides, *([f"{key}={clone or env['raw_database']}"] if key else [])]
        log_writer.write(f"Config from {env['name']}, over each flight's own: {', '.join(named)}")
    for problem in problems:
        log_writer.write(f"Couldn't read {problem}")
    if found:
        log_writer.write(
            f"Found {len(found)} flight{'s' if len(found) != 1 else ''} in {env['flights_dir']}/: "
            + ", ".join(f.name for f in found)
        )
    elif not problems:
        log_writer.write(f"There are no flights in {env['flights_dir']}/ at {sha[:12]}.")
    return Setup(sha, found, problems, overrides, [*overrides, *([key] if key else [])])


def _theirs(api: Any, flight: flights.Flight, deployed: dict[str, Any], keys: set[str]) -> Plan:
    """What a pull request changes in a flight another environment on the account deploys. `keys` are the config either
    environment sets, which differs between them whatever the pull request does."""
    existing = api.version(deployed["flight_id"], deployed["current_version"])
    own = flight.config or {}
    config = {k: v for k, v in (existing.get("config") or {}).items() if k not in keys}
    existing = {**existing, "config": {**config, **{k: own[k] for k in keys if k in own}}}
    return Plan(
        flight,
        "record",
        flight_id=str(deployed["flight_id"]),
        version=deployed["current_version"],
        existing=existing,
        wanted=flights.changes(flight, existing),
    )


def _plan(conn: Conn, api: Any, env: dict[str, Any], setup: Setup, trial: bool = False) -> list[Plan]:
    """What deploying each flight would send, from what MotherDuck has now. Reads only. With `trial`, for a pull
    request's runs, which have names of their own, a name another environment has is no clash."""
    deployed = {f["flight_name"]: f for f in api.list_flights()} if setup.found else {}
    by_id = {str(f["flight_id"]): f for f in deployed.values()}
    ours = {
        r["name"]: r
        for r in conn.execute("select * from flights where environment_id = %s", (env["id"],)).fetchall()
    }
    # Flight names are per account: another environment deploying as the same account owns its names.
    taken = {
        r["name"]: r
        for r in conn.execute(
            "select f.name, f.override_keys, e.flight_database_key, e.name as environment_name"
            " from flights f join environments e on e.id = f.environment_id"
            " where e.connection_id = %s and e.id <> %s",
            (env["connection_id"], env["id"]),
        ).fetchall()
    }
    plans: list[Plan] = []
    for flight in setup.found:
        if trial and flight.name in taken and flight.name in deployed:
            other = taken[flight.name]
            keys = {*setup.keys, *other["override_keys"], other["flight_database_key"]}
            plans.append(_theirs(api, flight, deployed[flight.name], keys))
            continue
        if flight.name in taken and not trial:
            plans.append(
                Plan(
                    flight,
                    "refused",
                    refused=f"{taken[flight.name]['environment_name']} already deploys a flight by that name as {env['username']}.",
                )
            )
            continue
        mine = ours.get(flight.name)
        moved = mine is not None and mine["flight_id"] is None
        current = by_id.get(str(mine["flight_id"])) if mine else None
        how = "record"
        if current is None and flight.name in deployed:
            current, how = deployed[flight.name], "take_over"
        if current is None:
            how = "again" if mine and not moved else "create"
            plan = Plan(flight, how, wanted=flights.changes(flight, None), moved=moved)
            plan.grant = list(flight.run_grantees or [])
            plans.append(plan)
            continue
        existing = api.version(current["flight_id"], current["current_version"])
        dropped = [k for k in (mine["override_keys"] if mine else []) if k not in setup.keys]
        if dropped and flight.config is None:
            # The repository says nothing about config: keep MotherDuck's, less what the environment set.
            flight.config = {k: v for k, v in (existing.get("config") or {}).items() if k not in dropped}
        plan = Plan(
            flight,
            how,
            flight_id=str(current["flight_id"]),
            version=current["current_version"],
            existing=existing,
            wanted=flights.changes(flight, existing),
            moved=moved,
        )
        if flight.run_grantees is not None:
            plan.grant, plan.revoke, plan.odd = flights.grant_changes(
                flight.run_grantees, api.grantees(current["flight_id"])
            )
        plans.append(plan)
    return plans


def deploy(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    log_writer: process.RunLog,
) -> str:
    """A Deploy Flights step: push every flight in the project's flights directory that differs from what's deployed,
    after a snapshot of the raw database; make each flight's Run grants match; and check what was deployed. Returns
    the step's status. Running them is a step of its own."""
    setup = _setup(conn, run, env, checkout, sha, log_writer)
    with worker.flight_api(token, worker.settings.work_dir) as api:
        missing = _missing_secrets(api, env, setup.found)
        if missing:
            for line in missing:
                log_writer.write(line)
            log_writer.write("Didn't deploy anything: every secret the flights use has to be there first.")
            return "failed"
        status = _deploy(conn, api, env, run, setup, log_writer)
    _missing(conn, env, setup.found, setup.problems, log_writer)
    return status


def _missing_secrets(api: Any, env: dict[str, Any], found: list[flights.Flight]) -> list[str]:
    """A line for each secret the flights name that the account doesn't have, with the flights that need it."""
    needed: dict[str, list[str]] = {}
    for flight in found:
        for name in flight.flight_secret_names or []:
            needed.setdefault(name, []).append(flight.name)
    if not needed:
        return []
    have = api.secret_names()
    return [
        f"Didn't find the secret {name} in {env['username']}'s account, which {', '.join(users)}"
        f" need{'s' if len(users) == 1 else ''}."
        for name, users in sorted(needed.items())
        if name.lower() not in have
    ]


def _deploy(
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    run: dict[str, Any],
    setup: Setup,
    log_writer: process.RunLog,
) -> str:
    ok = not setup.problems
    plans = _plan(conn, api, env, setup)
    for plan in plans:
        for note in plan.flight.notes:
            log_writer.write(f"{plan.flight.name}: {note}")
        if plan.how == "refused":
            log_writer.write(f"Didn't deploy {plan.flight.name}: {plan.refused}")
            ok = False
        elif plan.how == "again":
            log_writer.write(f"{plan.flight.name} is no longer in MotherDuck; deploying it again.")
        elif plan.how == "take_over":
            log_writer.write(
                f"Taking over {plan.flight.name}, which {env['username']} already has in MotherDuck."
            )
    plans = [p for p in plans if p.how != "refused"]
    if any(p.new or p.wanted for p in plans) and not _snapshot(api, env, run, log_writer):
        log_writer.write("Deployed nothing: a deploy keeps a restore point of the database first.")
        return "failed"

    pushed: list[Plan] = []
    for plan in plans:
        flight = plan.flight
        try:
            if plan.new:
                made = api.create(flight.name, plan.wanted)
                plan.flight_id, plan.version = str(made["flight_id"]), made["current_version"]
                log_writer.write(f"Created {flight.name} (version {plan.version})")
            elif plan.wanted:
                plan.version = api.update(plan.flight_id, plan.wanted)["current_version"]
                log_writer.write(
                    f"Updated {flight.name}: {flights.describe(plan.wanted)} (version {plan.version})"
                )
            else:
                log_writer.write(f"{flight.name} is up to date (version {plan.version})")
        except RunError as e:
            log_writer.write(f"Couldn't deploy {flight.name}: {e}")
            ok = False
            continue
        _record(conn, env, run, setup, plan)
        pushed.append(plan)

    ok = _grants(api, pushed, log_writer) and ok
    verified = _verify(api, pushed, log_writer)
    if not (ok and verified):
        return "failed"
    created = [p.flight.name for p in pushed if p.how == "create" and not p.moved]
    for row in conn.execute(
        f"select f.name from flights f where f.environment_id = %s and f.name = any(%s)"
        f" and {flight_starts.UNSCHEDULED_SQL} order by lower(f.name)",
        (env["id"], created),
    ).fetchall():
        log_writer.write(f"Nothing runs {row['name']} yet: add it to a job, or add a schedule on its page.")
    _prune(api, env, log_writer)
    return "success"


def _record(conn: Conn, env: dict[str, Any], run: dict[str, Any], setup: Setup, plan: Plan) -> None:
    changed = plan.new or bool(plan.wanted) or plan.how == "take_over"
    conn.execute(
        "insert into flights (environment_id, name, path, flight_id, version, deployed_sha, deployed_at,"
        " deployed_run_id, override_keys, remind_to_schedule, run_on_deploy, code_version)"
        " values (%(env)s, %(name)s, %(path)s, %(id)s, %(version)s, %(sha)s, now(), %(run)s, %(keys)s, %(remind)s,"
        " %(run_on_deploy)s, case when %(runs)s then %(version)s::integer end)"
        " on conflict (environment_id, name) do update set path = excluded.path,"
        " override_keys = excluded.override_keys,"
        " flight_id = excluded.flight_id, version = excluded.version, missing_since = null,"
        " delete_requested_by = null, delete_error = null, run_on_deploy = excluded.run_on_deploy,"
        # Versions start again with a new MotherDuck flight.
        " code_version = case when %(runs)s then excluded.code_version"
        "   when flights.flight_id is distinct from excluded.flight_id then null else flights.code_version end,"
        " motherduck_cron = case when flights.flight_id is distinct from excluded.flight_id then null"
        "   else flights.motherduck_cron end,"
        # Moved here: what it runs from now on is about this raw database.
        " raw_since = case when flights.flight_id is null then now() else flights.raw_since end,"
        " deployed_sha = case when %(changed)s or flights.flight_id is distinct from excluded.flight_id"
        "   then excluded.deployed_sha else flights.deployed_sha end,"
        " deployed_at = case when %(changed)s or flights.flight_id is distinct from excluded.flight_id"
        "   then excluded.deployed_at else flights.deployed_at end,"
        " deployed_run_id = case when %(changed)s or flights.flight_id is distinct from excluded.flight_id"
        "   then excluded.deployed_run_id else flights.deployed_run_id end",
        {
            "env": env["id"],
            "name": plan.flight.name,
            "path": plan.flight.path,
            "id": plan.flight_id,
            "version": plan.version,
            "sha": setup.sha,
            "run": run["id"],
            "changed": changed,
            "keys": setup.keys,
            "remind": plan.how == "create",
            "runs": plan.runs,
            "run_on_deploy": plan.flight.run_on_deploy,
        },
    )
    # Moved within the account: the flight it left behind is this one.
    conn.execute(
        "delete from left_behind_flights where connection_id = %s and flight_id = %s",
        (env["connection_id"], plan.flight_id),
    )


def _grants(api: Any, pushed: list[Plan], log_writer: process.RunLog) -> bool:
    """Make each flight's Run grants match its run_grantees, then read them back. A flight without the key keeps
    whatever grants it has."""
    ok = True
    for plan in pushed:
        if plan.flight.run_grantees is None:
            continue
        name = plan.flight.name
        try:
            for grantee in plan.grant:
                api.grant(plan.flight_id, grantee)
                log_writer.write(f"Granted run on {name} to {flights.grantee_words(grantee)}")
            for grantee in plan.revoke:
                api.grant(plan.flight_id, grantee, revoke=True)
                log_writer.write(f"Revoked run on {name} from {flights.grantee_words(grantee)}")
            for odd in plan.odd:
                log_writer.write(
                    f"Left {odd}'s grant on {name} alone: remove it in MotherDuck if it shouldn't be there."
                )
            grant, revoke, _ = flights.grant_changes(plan.flight.run_grantees, api.grantees(plan.flight_id))
        except RunError as e:
            log_writer.write(f"Couldn't set who may run {name}: {e}")
            ok = False
            continue
        if grant or revoke:
            log_writer.write(f"{name}'s grants don't match its run_grantees after setting them.")
            ok = False
    return ok


def _verify(api: Any, pushed: list[Plan], log_writer: process.RunLog) -> bool:
    """Read back each flight that changed and compare it with the repository."""
    changed = [p for p in pushed if p.new or p.wanted]
    if not changed:
        return True
    try:
        listed = {str(f["flight_id"]): f for f in api.list_flights()}
    except RunError as e:
        log_writer.write(f"Couldn't read back what was deployed: {e}")
        return False
    ok = True
    for plan in changed:
        current = listed.get(str(plan.flight_id))
        try:
            if current is None:
                raise RunError("it isn't in MotherDuck")
            differs = flights.changes(plan.flight, api.version(plan.flight_id, current["current_version"]))
        except RunError as e:
            log_writer.write(f"Couldn't check {plan.flight.name} after deploying it: {e}")
            ok = False
            continue
        if differs:
            log_writer.write(
                f"{plan.flight.name} doesn't match the repository after deploying: {flights.describe(differs)}"
            )
            ok = False
    if ok:
        log_writer.write(
            f"Checked {len(changed)} deployed flight{'s' if len(changed) != 1 else ''} against the repository"
        )
    return ok


# Running


def run_flights(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    step: dict[str, Any],
    token: str,
    heartbeat: process.Heartbeat,
    log_writer: process.RunLog,
) -> str:
    """A Run Flights step: run the flights it's set to side by side, as they were deployed, and wait until each has
    finished and what it loaded can be read. Returns the step's status. Raises Cancelled."""
    chosen, problems = _to_run(conn, env, step)
    for problem in problems:
        log_writer.write(problem)
    if step["which"] == steps.CHANGED:
        for name in _left_for_later(conn, env, run):
            log_writer.write(f"Didn't run {name}: its run_on_deploy is false.")
    carried = _carried(conn, run)
    for f in chosen:
        if f["id"] in carried:
            log_writer.write(f"Skipped {f['name']}: it succeeded before this rerun.")
    left = [f for f in chosen if f["id"] not in carried]
    if chosen and not left:
        return "failed" if problems else "success"
    chosen = left
    waiting = 0
    if step["which"] != steps.CHANGED and not step.get("every_run"):
        done = cadence.not_due(conn, chosen, datetime.now(UTC))
        for f in chosen:
            if at := done.get(f["id"]):
                when = at.astimezone(schedules.zone(f["cadence_timezone"]))
                log_writer.write(
                    f"Skipped {f['name']}: it ran at {when:%Y-%m-%d %H:%M}, and its cadence is"
                    f" {cadence.describe(f, sentence=True)}."
                )
        waiting = len(done)
        chosen = [f for f in chosen if f["id"] not in done]
    if not chosen:
        if not problems:
            log_writer.write(
                "Every flight has run since it last changed."
                if step["which"] == steps.CHANGED
                else "No flight is due yet."
                if waiting
                else f"{env['name']} has no flights to run."
            )
        return "failed" if problems else "success"
    by_id = {str(f["flight_id"]): f for f in chosen}
    with worker.flight_api(token, worker.settings.work_dir) as api:
        results = _run_and_wait(
            worker,
            api,
            [(f["name"], str(f["flight_id"]), None) for f in chosen],
            heartbeat,
            log_writer,
            at_once=step.get("at_once"),
            going=lambda flight_id: _already_going(api, by_id[flight_id], step),
            started=lambda _name, flight_id, found: _record_run(conn, run, by_id[flight_id], found),
            joined=lambda _name, flight_id, found: _record_run(
                conn, run, by_id[flight_id], found, started=False
            ),
            polled=lambda _name, flight_id, found: _update_run(conn, by_id[flight_id], found),
            finished=lambda _name, flight_id, _result, _found: _finish_run(
                worker, conn, api, by_id[flight_id], token
            ),
        )
    ok = not problems and all(r["status"] == "succeeded" for r in results.values())
    return "success" if ok else "failed"


def _carried(conn: Conn, run: dict[str, Any]) -> set[int]:
    """The flights that succeeded in the step this rerun picks up at, unless they've changed since or load another raw
    database now."""
    rows = conn.execute(
        "select f.id from run_flight_runs w join flight_runs r on r.id = w.flight_run_id"
        " join flights f on f.id = r.flight_id and f.flight_id = r.motherduck_flight_id"
        " where w.run_id = %s and w.carried and coalesce(r.flight_version >= f.code_version, true)"
        " and (f.raw_since is null or r.created_at >= f.raw_since)",
        (run["id"],),
    ).fetchall()
    return {r["id"] for r in rows}


# Whether a flight `f` is changed: no run of it has succeeded since its code, requirements or config last did.
CHANGED_SQL = (
    "f.code_version is not null and f.run_on_deploy and not exists (select 1 from flight_runs r"
    " where r.flight_id = f.id and r.motherduck_flight_id = f.flight_id and r.status = 'succeeded'"
    " and r.flight_version >= f.code_version and (f.raw_since is null or r.created_at >= f.raw_since))"
)


def _left_for_later(conn: Conn, env: dict[str, Any], run: dict[str, Any]) -> list[str]:
    """The flights this run deployed a change to that aren't to run once deployed."""
    rows = conn.execute(
        "select name from flights where environment_id = %s and deployed_run_id = %s and not run_on_deploy"
        " and code_version = version order by name",
        (env["id"], run["id"]),
    ).fetchall()
    return [r["name"] for r in rows]


def _to_run(conn: Conn, env: dict[str, Any], step: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The flights a step runs, and a line for each one it can't."""
    rows = conn.execute(
        f"select f.*, ({CHANGED_SQL}) as changed from flights f where f.environment_id = %s order by f.name",
        (env["id"],),
    ).fetchall()
    if step["which"] == steps.CHOSEN:
        by_name = {r["name"]: r for r in rows}
        found = [by_name[n] for n in step["flights"] if n in by_name]
        problems = [f"{env['name']} has no flight named {n}." for n in step["flights"] if n not in by_name]
        problems += [f"{f['name']} hasn't been deployed yet." for f in found if f["flight_id"] is None]
        return [f for f in found if f["flight_id"] is not None], problems
    here = [r for r in rows if r["flight_id"] is not None and r["missing_since"] is None]
    return [r for r in here if step["which"] == steps.ALL or r["changed"]], []


def _already_going(
    api: Any, flight: dict[str, Any], step: dict[str, Any]
) -> tuple[dict[str, Any], bool] | None:
    """The flight's run that's already going, and whether it will do: a run of what it was before it changed won't."""
    newest = api.runs(flight["flight_id"], 1)
    if not newest or run_values(newest[0])["status"] in flights.FINISHED:
        return None
    old = (
        step["which"] == steps.CHANGED
        and newest[0].get("flight_version") is not None
        and newest[0]["flight_version"] < flight["code_version"]
    )
    return newest[0], not old


def _record_run(
    conn: Conn, run: dict[str, Any], flight: dict[str, Any], found: dict[str, Any], started: bool = True
) -> None:
    """Record a run a step waits for, one it started or one that was going, so the flight's page and the run's show
    it. Reading the flight's runs then follows it like any other, and finds it already known."""
    values = {**run_values(found), "flight": flight["id"], "job_run": run["id"] if started else None}
    if started:
        # Someone asked for a run the worker hasn't started yet: this is it.
        asked = conn.execute(
            "update flight_runs set run_number = %(run_number)s, run_uuid = %(run_uuid)s, status = %(status)s,"
            " is_scheduled = %(is_scheduled)s, flight_version = %(flight_version)s, started_at = %(started_at)s,"
            " motherduck_flight_id = %(md)s where id = (select id from flight_runs where flight_id = %(flight)s"
            "   and status = 'requested' order by id limit 1) returning id",
            {**values, "md": flight["flight_id"]},
        ).fetchone()
    else:
        asked = None
    row = (
        asked
        or conn.execute(
            "insert into flight_runs (flight_id, run_number, run_uuid, status, is_scheduled, flight_version,"
            " started_by, created_at, started_at, trigger, job_run_id)"
            " values (%(flight)s, %(run_number)s, %(run_uuid)s, %(status)s, %(is_scheduled)s, %(flight_version)s,"
            " %(started_by)s, coalesce(%(created_at)s, now()), %(started_at)s,"
            " case when %(job_run)s::bigint is null then null else 'job' end, %(job_run)s)"
            " on conflict on constraint flight_runs_number do update set"
            " trigger = coalesce(excluded.trigger, flight_runs.trigger),"
            " job_run_id = coalesce(excluded.job_run_id, flight_runs.job_run_id) returning id",
            values,
        ).fetchone()
    )
    assert row is not None
    conn.execute(
        "insert into run_flight_runs (run_id, flight_run_id, step) values (%s, %s, (select position from run_steps"
        " where run_id = %s and kind = 'run_flights' and status = 'running')) on conflict do nothing",
        (run["id"], row["id"], run["id"]),
    )


def _update_run(conn: Conn, flight: dict[str, Any], found: dict[str, Any]) -> None:
    """Keep a run a step is waiting on up to date while it goes, since the worker's usual reading of runs may wait
    behind a build."""
    conn.execute(
        "update flight_runs r set status = %(status)s, flight_version = %(flight_version)s,"
        " started_at = %(started_at)s where r.flight_id = %(flight)s and r.motherduck_flight_id = %(md)s"
        " and r.run_number = %(run_number)s and r.status in ('pending', 'running')",
        {**run_values(found), "flight": flight["id"], "md": flight["flight_id"]},
    )


def _finish_run(worker: Worker, conn: Conn, api: Any, flight: dict[str, Any], token: str) -> None:
    """Record how a run a step waited on ended, with its log, alerts and landing, as reading the flight's runs does.
    If something else is reading them, this waits for it, so what comes next finds what the run loaded."""
    deadline = time.monotonic() + READ_WAIT_SECONDS
    key = (LOCK_SPACE, flight["environment_id"])
    while not conn.execute("select pg_try_advisory_lock(%s, %s) as ok", key).fetchone()["ok"]:
        if time.monotonic() > deadline:
            log.warning("The runs of flight %s are still being read elsewhere", flight["name"])
            return
        time.sleep(0.5)
    try:
        now = conn.execute("select * from flights where id = %s", (flight["id"],)).fetchone()
        if now is not None and now["flight_id"] is not None:
            read_runs(worker, conn, api, now, token)
    except RunError as e:
        log.warning("Couldn't record the end of a run of flight %s: %s", flight["name"], e)
    finally:
        conn.execute("select pg_advisory_unlock(%s, %s)", key)


def _run_and_wait(
    worker: Worker,
    api: Any,
    items: list[tuple[str, str, int | None]],
    heartbeat: process.Heartbeat,
    log_writer: process.RunLog,
    limited: dict[str, int] | None = None,
    at_once: int | None = None,
    started: Callable[[str, str, dict[str, Any]], None] | None = None,
    finished: Callable[[str, str, dict[str, Any], dict[str, Any] | None], None] | None = None,
    polled: Callable[[str, str, dict[str, Any]], None] | None = None,
    going: Callable[[str], tuple[dict[str, Any], bool] | None] | None = None,
    joined: Callable[[str, str, dict[str, Any]], None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Run each flight (name, id, max runtime) once, `at_once` at a time if given, and wait for them all. Returns each
    one's {status, run_number, tail}, where status is a run status, "not started" or "timed out". A flight in `limited`
    ran under that many seconds' limit, so a run cut off near it was stopped by the limit, not by a fault.
    `started` is called as each run starts, with its name, id and run as MotherDuck has it, `polled` each time a run
    that's still going is read, the same way, and `finished` as it ends, with its name, id, result and run (None when
    Duckbuild stopped waiting for it).
    `going` says whether a flight has a run already going, as that run and whether it will do. One that will is waited
    for in place of a new one, and `joined` is called with it; one that won't is waited out first. With it, a run is
    waited for as long as MotherDuck keeps it going; without it, until a while after its max runtime."""
    results: dict[str, dict[str, Any]] = {}
    waiting = list(items)
    pending: dict[str, tuple[str, int, float]] = {}
    ours: set[str] = set()
    # Flights waiting for a run of an older version to end.
    held_up: set[str] = set()
    patience = UNSEEN_SECONDS + (0 if going else max((runtime or 3600 for _, _, runtime in items), default=0))
    while waiting or pending:
        if heartbeat.cancel_requested.is_set():
            for name, (flight_id, number, _) in pending.items():
                if name not in ours:
                    continue  # Someone else's run, which goes on.
                with contextlib.suppress(RunError):
                    api.cancel(flight_id, number)
            raise Cancelled()
        worker.check_stopping()
        later: list[tuple[str, str, int | None]] = []
        while waiting and (at_once is None or len(pending) < at_once):
            name, flight_id, runtime = waiting.pop(0)
            if going and (already := going(flight_id)):
                found, will_do = already
                number = found["run_number"]
                if will_do:
                    log_writer.write(f"{name} is already running: waiting for run {number}")
                    if joined:
                        joined(name, flight_id, found)
                    pending[name] = (flight_id, number, time.monotonic() + patience)
                else:
                    if name not in held_up:
                        held_up.add(name)
                        log_writer.write(f"Waiting for {name}'s run {number}, of the version before, to end")
                    later.append((name, flight_id, runtime))
                continue
            try:
                run = api.run(flight_id)
            except RunError as e:
                log_writer.write(f"Couldn't start {name}: {e}")
                results[name] = {"status": "not started", "run_number": None, "tail": [str(e)]}
                continue
            number = run["run_number"]
            log_writer.write(f"Started run {number} of {name}")
            ours.add(name)
            if started:
                started(name, flight_id, run)
            pending[name] = (flight_id, number, time.monotonic() + patience)
        waiting += later
        for name, (flight_id, number, deadline) in list(pending.items()):
            found = next((r for r in api.runs(flight_id, 5) if r["run_number"] == number), None)
            status = flights.run_status(found.get("status"), found.get("exit_code")) if found else None
            if found is None or status not in flights.FINISHED:
                if found is not None and polled:
                    polled(name, flight_id, found)
                if found is not None and going:
                    pending[name] = (flight_id, number, time.monotonic() + patience)
                    continue
                if time.monotonic() > deadline:
                    del pending[name]
                    log_writer.write(f"Stopped waiting for {name}'s run {number}.")
                    results[name] = {"status": "timed out", "run_number": number, "tail": []}
                    if finished:
                        finished(name, flight_id, results[name], None)
                continue
            del pending[name]
            try:
                tail = api.logs(flight_id, number, 20)
            except RunError as e:
                tail = [f"Couldn't read its log: {e}"]
            if status == "interrupted" and limited and name in limited:
                status = "stopped at the limit"
            results[name] = {"status": status, "run_number": number, "tail": tail}
            log_writer.write(f"{name}'s run {number}: {status}")
            if status not in flight_checks.PASSED:
                for line in tail:
                    log_writer.write(f"  {line}")
            if finished:
                finished(name, flight_id, results[name], found)
        if pending or later:
            log_writer.flush()
            time.sleep(worker.flight_poll_seconds)
    return results


def _snapshot(api: Any, env: dict[str, Any], run: dict[str, Any], log_writer: process.RunLog) -> bool:
    """Take a named snapshot of the environment's raw database before the first change, so it can be restored.
    Returns whether the deploy may go on.

    A database that doesn't exist yet has nothing to keep. When nothing has been written since the latest snapshot
    and it already has a name, for example from another deployer, that one is the restore point. A snapshot that
    can't be taken stops the deploy, unless the environment allows deploying without one.
    """
    database = env["raw_database"]
    name = flights.snapshot_name(run["id"])
    try:
        if not api.database_exists(database):
            return True
        api.snapshot(database, name)
        log_writer.write(f"Took the snapshot {name} of {database}")
        return True
    except RunError as e:
        error = e
    if "already has a name" in str(error).lower():
        try:
            latest = api.latest_snapshot_name(database)
        except RunError:
            latest = None
        if latest:
            log_writer.write(
                f"Nothing has been written to {database} since its snapshot {latest}, so that's the restore point."
            )
            return True
    if env["deploy_without_snapshot"]:
        log_writer.write(f"Couldn't take a named snapshot of {database}, so deploying without one: {error}")
        return True
    log_writer.write(f"Couldn't take a named snapshot of {database}: {error}")
    return False


def _prune(api: Any, env: dict[str, Any], log_writer: process.RunLog) -> None:
    """Take the names off this environment's deploy snapshots older than it keeps them, so MotherDuck's usual
    retention can collect them. Only names Duckbuild gave are touched."""
    database = env["raw_database"]
    cutoff = datetime.now(UTC) - timedelta(days=env["snapshot_keep_days"])
    try:
        if not api.database_exists(database):
            return
        for snapshot in api.named_snapshots(database, flights.SNAPSHOT_PREFIX):
            taken = snapshot["created_ts"]
            if taken.tzinfo is None:
                taken = taken.replace(tzinfo=UTC)
            if taken < cutoff:
                api.unname_snapshot(database, snapshot["snapshot_name"])
                log_writer.write(
                    f"Took the name off {snapshot['snapshot_name']}, older than {env['snapshot_keep_days']} days"
                )
    except RunError as e:
        log_writer.write(f"Couldn't tidy up old deploy snapshots of {database}: {e}")


def _missing(
    conn: Conn,
    env: dict[str, Any],
    found: list[flights.Flight],
    problems: list[str],
    log_writer: process.RunLog,
) -> None:
    """Mark flights that are no longer in the repository. They stay deployed until a person deletes them."""
    names = [f.name for f in found]
    unreadable = [p.split(":", 1)[0] for p in problems]
    for row in conn.execute(
        "update flights set missing_since = coalesce(missing_since, now())"
        " where environment_id = %s and not (name = any(%s)) and not (path = any(%s)) returning name",
        (env["id"], names, unreadable),
    ).fetchall():
        log_writer.write(
            f"{row['name']} is no longer in {env['flights_dir']}/. It stays deployed in MotherDuck"
            " until someone deletes it, there or from this environment's page."
        )


# Checking a pull request's flights, or previewing a deploy


def check(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Preview an environment's deploy: what deploying what it follows would change, flight by flight. It runs no
    code. A pull request's flights are checked by its CI job's Check Flights step (check_step)."""
    from duckbuild.worker.main import ENVIRONMENT_FOR_RUN

    run_dir = worker.settings.work_dir / "runs" / str(run["id"])
    log_writer = process.RunLog(conn, run["id"])
    heartbeat = process.Heartbeat(worker.connect, run["id"], worker.heartbeat_seconds)
    heartbeat.start()
    try:
        env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
        assert env is not None
        token = worker._open_token(env)
        log_writer.secrets.append(token)
        project = conn.execute("select repo_url from projects where id = %s", (env["project_id"],)).fetchone()
        assert project is not None
        _, sha, checkout = worker._checkout(conn, run, env, project, log_writer, run_dir)
        report = _deploy_report(worker, conn, run, env, checkout, sha, token, log_writer)
        conn.execute("update runs set flights_report = %s where id = %s", (Jsonb(report), run["id"]))
        failed = _fails(report)
        worker._finish(conn, run["id"], "failed" if failed else "success", exit_code=1 if failed else 0)
    except Cancelled:
        log_writer.write("Cancelled.")
        worker._finish(conn, run["id"], "cancelled")
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Flights check %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def _deploy_report(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    log_writer: process.RunLog,
) -> dict[str, Any]:
    """What deploying a commit's flights to an environment would change, with the secrets its account is missing."""
    setup = _setup(conn, run, env, checkout, sha, log_writer)
    with worker.flight_api(token, worker.settings.work_dir) as api:
        plans = _plan(conn, api, env, setup)
        secrets = _missing_secrets(api, env, setup.found)
    report = _report(env, setup, plans)
    report["problems"] = [*report["problems"], *secrets]
    report["environment"] = env["name"]
    for line in secrets:
        log_writer.write(line)
    _write_plan(report, env, log_writer)
    return report


def _fails(report: dict[str, Any]) -> bool:
    return bool(report["problems"]) or any(f["change"] == "refused" for f in report["flights"])


def _deploying(conn: Conn, env: dict[str, Any]) -> dict[str, Any] | None:
    """The environment a pull request's flights deploy to once it merges, to compare with: the CI job's own if a merge
    or release job of its deploys flights, otherwise production's, otherwise the first that does."""
    from duckbuild.worker.main import ENVIRONMENT_FOR_RUN

    row = conn.execute(
        "select e.id from environments e where e.project_id = %s and e.raw_database is not null"
        " and exists (select 1 from jobs j where j.environment_id = e.id and j.enabled and j.on_merges_and_releases"
        " and j.steps @> jsonb_build_array(jsonb_build_object('kind', 'deploy_flights')))"
        " order by e.id = %s desc, e.production desc, e.id limit 1",
        (env["project_id"], env["id"]),
    ).fetchone()
    return conn.execute(ENVIRONMENT_FOR_RUN, (row["id"],)).fetchone() if row else None


def check_step(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    log_writer: process.RunLog,
) -> str:
    """A CI job's Check Flights step: what deploying the pull request's flights would change in the environment that
    deploys them once it merges, failing on a problem, such as a secret its account doesn't have. It deploys and runs
    nothing. Returns the step's status."""
    target = _deploying(conn, env)
    if target is None:
        if not env["raw_database"]:
            log_writer.write(
                "No environment deploys flights on a merge or release, so there's nothing to check."
            )
            return "success"
        target = env
    if target["id"] != env["id"]:
        try:
            token = worker._open_token(target)
        except RunError as e:
            raise RunError(f"Couldn't read {target['name']}'s flights: {e}") from e
        log_writer.secrets.append(token)
    log_writer.write(f"Checking what deploying this pull request's flights to {target['name']} would change.")
    # Read as a deploy would, with the environment's own raw database as the key's value.
    report = _deploy_report(
        worker, conn, {**run, "kind": "flights_check"}, target, checkout, sha, token, log_writer
    )
    conn.execute("update runs set deploy_report = %s where id = %s", (Jsonb(report), run["id"]))
    return "failed" if _fails(report) else "success"


def _report(env: dict[str, Any], setup: Setup, plans: list[Plan]) -> dict[str, Any]:
    """The plan as a check run and comment show it: each flight a deploy would change, with its fields, config
    keys (old and new values), grants and whether it would run."""
    out: list[dict[str, Any]] = []
    unchanged = 0
    for plan in plans:
        entry: dict[str, Any] = {
            "name": plan.flight.name,
            "path": plan.flight.path,
            "fields": [],
            "config": [],
        }
        if plan.how == "refused":
            out.append({**entry, "change": "refused", "error": plan.refused})
            continue
        if not (plan.new or plan.wanted or plan.grant or plan.revoke or plan.how == "take_over"):
            unchanged += 1
            continue
        old = (plan.existing or {}).get("config") or {}
        new = plan.wanted.get("config")
        entry.update(
            change={"create": "new", "again": "new", "take_over": "take_over"}.get(plan.how, "changed"),
            fields=[flights.FIELD_NAMES[k] for k in plan.wanted if k != "config" or not plan.new],
            config=flights.config_changes(None if plan.new else old, new) if new is not None else [],
            grant=[flights.grantee_words(g) for g in plan.grant],
            revoke=[flights.grantee_words(g) for g in plan.revoke],
            runs_on_deploy=plan.runs and plan.flight.run_on_deploy,
        )
        if plan.how == "take_over":
            entry["version"] = plan.version
        out.append(entry)
    return {"problems": setup.problems, "flights": out, "unchanged": unchanged, "database": None}


def _write_plan(report: dict[str, Any], env: dict[str, Any], log_writer: process.RunLog) -> None:
    if report["flights"]:
        log_writer.write(f"Deploying this to {env['name']} would:")
        for entry in report["flights"]:
            log_writer.write(f"  {entry['name']}: {flights.change_words(entry)}")
    elif not report["problems"]:
        log_writer.write(f"Deploying this would change nothing in {env['name']}.")
    if report["unchanged"]:
        log_writer.write(
            f"{report['unchanged']} flight{'s are' if report['unchanged'] != 1 else ' is'} up to date."
        )


# Running a pull request's flights


def run_pull_request(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    step: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    heartbeat: process.Heartbeat,
    log_writer: process.RunLog,
) -> str:
    """A CI job's Run Flights step: run each flight the pull request changes, as a flight of its own (pr-<n>-<name>),
    writing to a clone of the environment's raw database that the run's dbt steps then read, under the environment's
    time limit for pull requests. While none has changed since they all passed, none is run again and the build reads
    what they loaded, which saves their sources' quotas. Returns the step's status. Raises Cancelled."""
    number = run["pr_number"]
    setup = _setup(conn, run, env, checkout, sha, log_writer)
    if setup.problems:
        return "failed"
    key = env["flight_database_key"]
    with worker.flight_api(token, worker.settings.work_dir) as api:
        plans = [p for p in _plan(conn, api, env, setup, trial=True) if p.runs]
        report = _report(env, setup, plans)
        entries = {e["name"]: e for e in report["flights"]}
        plans = [p for p in plans if p.flight.name in entries]
        to_run = []
        for plan in plans:
            if plan.flight.run_on_pull_request:
                to_run.append(plan)
            else:
                log_writer.write(f"Didn't run {plan.flight.name}: its run_on_pull_request is false.")
        if not plans:
            log_writer.write(
                "The pull request changes no flights, so the build reads the raw database as it is."
            )
        elif not key:
            log_writer.write(
                f"Ran nothing: {env['name']} has no database config key, so a run couldn't be kept out of"
                f" {env['raw_database']}."
            )
        if not to_run or not key:
            return "success"
        missing = _missing_secrets(api, env, [p.flight for p in to_run])
        if missing:
            for line in missing:
                log_writer.write(line)
            return "failed"
        clone = ci.pr_database(env["raw_database"], number)
        trials, limited = _trials(env, number, clone, to_run)
        rows = _still_stands(conn, api, env, run, clone, {t.plan.flight.name: t.fingerprint for t in trials})
        if rows is None:
            _clone(conn, api, env, run, clone, log_writer)
            rows = _run_trials(
                worker, conn, api, env, run, step, clone, trials, limited, entries, heartbeat, log_writer
            )
        else:
            log_writer.write(
                f"No flight has changed since run #{runs.numbered(conn, next(iter(rows.values()))['run_id'])['number']}"
                f" ran them, so the build reads"
                f" {clone} as it left it."
            )
        run["raw_clone"] = report["database"] = clone
        conn.execute("update runs set raw_clone = %s where id = %s", (clone, run["id"]))
    for trial in trials:
        name = trial.plan.flight.name
        if name in rows:
            outcome = flight_checks.outcome(
                conn,
                worker.settings.artifacts_dir,
                env,
                run["id"],
                rows[name],
                trial.plan.flight.chart,
                clone,
            )
            entries[name]["run"] = outcome
            _write_outcome(worker, conn, name, outcome, log_writer)
    conn.execute("update runs set flights_report = %s where id = %s", (Jsonb(report), run["id"]))
    passed = all(name in rows and rows[name]["passed"] for name in (t.plan.flight.name for t in trials))
    return "success" if passed else "failed"


@dataclass
class Trial:
    """A flight as a pull request runs it."""

    plan: Plan
    flight: flights.Flight
    fingerprint: str


def _trials(
    env: dict[str, Any], number: int, clone: str, to_run: list[Plan]
) -> tuple[list[Trial], dict[str, int]]:
    """Each flight as the pull request's own, and the seconds of those held to the environment's limit."""
    limit = env["pr_flight_minutes"] * 60
    trials: list[Trial] = []
    limited: dict[str, int] = {}
    for plan in to_run:
        flight = plan.flight
        name = flights.pr_name(number, flight.name)
        runtime = min(limit, flight.max_runtime_sec or limit)
        # What the manifest leaves out is whatever the deployed flight has, as a deploy would leave it.
        kept = {
            k: (plan.existing or {}).get(k)
            for k in ("access_token_name", "flight_secret_names", "instance_type")
            if getattr(flight, k) is None and (plan.existing or {}).get(k) is not None
        }
        trial = replace(
            flight,
            name=name,
            config={
                **(flight.config or {}),
                env["flight_database_key"]: clone,
                flights.PR_CONFIG: str(number),
            },
            max_runtime_sec=runtime,
            run_grantees=None,
            **kept,
        )
        if runtime < (flight.max_runtime_sec or 0) or not flight.max_runtime_sec:
            limited[name] = runtime
        trials.append(Trial(plan, trial, _fingerprint(trial)))
    return trials, limited


def _run_trials(
    worker: Worker,
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    run: dict[str, Any],
    step: dict[str, Any],
    clone: str,
    trials: list[Trial],
    limited: dict[str, int],
    entries: dict[str, dict[str, Any]],
    heartbeat: process.Heartbeat,
    log_writer: process.RunLog,
) -> dict[str, dict[str, Any]]:
    """Deploy the pull request's flights and run each once. Returns their runs as kept, by flight; what stopped one
    from running goes in its entry of the report."""
    number = run["pr_number"]
    ours = {
        r["name"]: str(r["flight_id"])
        for r in conn.execute(
            "select name, flight_id from pull_request_flights where environment_id = %s and pr_number = %s",
            (env["id"], number),
        ).fetchall()
    }
    rows: dict[str, dict[str, Any]] = {}
    deployed = {f["flight_name"]: f for f in api.list_flights()}
    items: list[tuple[str, str, int | None]] = []
    ran: dict[str, Trial] = {}
    for trial in trials:
        flight, name = trial.plan.flight, trial.flight.name
        current = deployed.get(name)
        try:
            if current is not None and str(current["flight_id"]) != ours.get(name):
                raise RunError(
                    f"{env['username']} already has a flight called {name} that Duckbuild didn't make"
                )
            if current is None:
                flight_id = str(api.create(name, flights.changes(trial.flight, None))["flight_id"])
                conn.execute(
                    "insert into pull_request_flights (project_id, pr_number, environment_id, name, flight_id)"
                    " values (%s, %s, %s, %s, %s) on conflict (environment_id, pr_number, name)"
                    " do update set flight_id = excluded.flight_id",
                    (env["project_id"], number, env["id"], name, flight_id),
                )
            else:
                flight_id = str(current["flight_id"])
                wanted = flights.changes(trial.flight, api.version(flight_id, current["current_version"]))
                if wanted:
                    api.update(flight_id, wanted)
        except RunError as e:
            log_writer.write(f"Couldn't set up {name}: {e}")
            entries[flight.name]["run"] = {"status": "not started", "error": str(e)}
            continue
        log_writer.write(f"Deployed {flight.name} as {name}, writing to {clone}")
        items.append((name, flight_id, trial.flight.max_runtime_sec))
        ran[name] = trial

    kept: dict[str, int] = {}

    def start(name: str, flight_id: str, found: dict[str, Any]) -> None:
        values = run_values(found)
        keep_chart(conn, api, flight_id, values["flight_version"])
        row = conn.execute(
            "insert into pull_request_flight_runs (run_id, name, flight_id, run_number, flight_version, status, passed,"
            " fingerprint, created_at, started_at)"
            " values (%s, %s, %s, %s, %s, 'running', false, %s, coalesce(%s, now()), %s) returning id",
            (
                run["id"],
                ran[name].plan.flight.name,
                flight_id,
                values["run_number"],
                values["flight_version"],
                ran[name].fingerprint,
                values["created_at"],
                values["started_at"],
            ),
        ).fetchone()
        assert row is not None
        kept[name] = row["id"]
        page = runs.numbered(conn, run["id"])["path"]
        log_writer.write(f"  Watch it at {worker.settings.base_url}{page}/flights/{row['id']}")

    def finish(name: str, flight_id: str, result: dict[str, Any], found: dict[str, Any] | None) -> None:
        flight = ran[name].plan.flight
        rows[flight.name] = _keep_pr_run(
            conn, api, env, clone, kept[name], flight.name, flight_id, result, found, log_writer.secrets
        )

    at_once = min(step.get("at_once") or PR_AT_ONCE, PR_AT_ONCE)
    results = _run_and_wait(worker, api, items, heartbeat, log_writer, limited, at_once, start, finish)
    for name, result in results.items():
        flight = ran[name].plan.flight
        if flight.name not in rows:
            error = result["tail"][0] if result["tail"] else None
            entries[flight.name]["run"] = {
                "status": result["status"],
                "tail": result["tail"],
                "external": flight_checks.external(error),
            }
    return rows


def _write_outcome(
    worker: Worker, conn: Conn, name: str, outcome: dict[str, Any], log_writer: process.RunLog
) -> None:
    log_writer.write(f"{name}: {flight_checks.status_words(outcome)}")
    url = f"{worker.settings.base_url}{runs.numbered(conn, outcome['check_run'])['path']}/flights/{outcome['id']}"
    log_writer.write(f"  Flight run {outcome['id']}: {url}")
    for note in flight_checks.notes(outcome):
        log_writer.write(f"  {note}")
    for table in outcome["tables"]:
        log_writer.write(
            f"  {table['name']} rows: {table['rows']} ({outcome['environment']}: {table['production']})"
        )
    for warning in outcome["warnings"]:
        log_writer.write(f"  Warning: {warning}")


def _fingerprint(trial: flights.Flight) -> str:
    """A hash of everything a pull request's run of a flight runs with. Its chart changes nothing about the run."""
    fields = {k: v for k, v in flights.changes(trial, None).items() if k != "chart"}
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def clone_runs(conn: Conn, run: dict[str, Any]) -> list[dict[str, Any]]:
    """The pull request flight runs that loaded the clone a run reads: its own, or an earlier run's."""
    return conn.execute(
        "select x.* from pull_request_databases d join pull_request_flight_runs x on x.run_id = d.flights_run_id"
        " where d.environment_id = %s and d.pr_number = %s and d.name = %s order by x.name",
        (run["environment_id"], run["pr_number"], run["raw_clone"]),
    ).fetchall()


def _still_stands(
    conn: Conn, api: Any, env: dict[str, Any], run: dict[str, Any], clone: str, wanted: dict[str, str]
) -> dict[str, dict[str, Any]] | None:
    """What the pull request's flights loaded before, as their runs by name, when the clone can be read as it is:
    exactly these flights, with these fingerprints, loaded it and all passed. None when they have to run, as when the
    job's last run of this same commit passed, since then someone asked to run it again."""
    rows = clone_runs(conn, {**run, "raw_clone": clone})
    if not rows or not all(r["passed"] for r in rows):
        return None
    if {r["name"]: r["fingerprint"] for r in rows} != wanted or not api.database_exists(clone):
        return None
    if rows[0]["run_id"] != run["id"]:
        last = conn.execute(
            "select status::text as status, pr_sha from runs where job_id = %s and pr_number = %s and id < %s"
            " and status <> 'cancelled' order by id desc limit 1",
            (run["job_id"], run["pr_number"], run["id"]),
        ).fetchone()
        if last is not None and last["status"] == "success" and last["pr_sha"] == run["pr_sha"]:
            return None
    return {r["name"]: r for r in rows}


def _keep_pr_run(
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    clone: str,
    row_id: int,
    name: str,
    flight_id: str,
    result: dict[str, Any],
    found: dict[str, Any] | None,
    secrets: list[str],
) -> dict[str, Any]:
    """Record how a pull request's flight run ended, with its log, which MotherDuck drops along with the flight."""
    values: dict[str, Any] = run_values(found) if found else {"status": "error"}
    text, truncated, wrote, nothing = None, False, None, []
    if found:
        text, truncated = _read_log(api, flight_id, result["run_number"], secrets)
        run_uuid = values["run_uuid"] if values["status"] == "succeeded" else None
        wrote, nothing = _wrote(api, flight_id, name, run_uuid, text, truncated, clone)
        database = env["raw_database"]
        if wrote is not None:
            # A flight may name its tables by the environment's database even as it writes to the clone.
            named = [landings.as_own(t, clone, database) for t in wrote]
            wrote = sorted(set(landings.in_database(named, database) or []))
        nothing = [t for t in (landings.as_own(t, clone, database) for t in nothing) if t in (wrote or [])]
    row = conn.execute(
        "update pull_request_flight_runs set status = %(status)s, passed = %(passed)s, exit_code = %(exit_code)s,"
        " error = %(error)s, started_at = coalesce(%(started_at)s, started_at), ended_at = %(ended_at)s, log = %(log)s,"
        " log_truncated = %(truncated)s, wrote = %(wrote)s, empty = %(empty)s where id = %(id)s returning *",
        {
            "id": row_id,
            "status": values["status"],
            "passed": result["status"] in flight_checks.PASSED,
            "exit_code": values.get("exit_code"),
            "error": None if found else "Duckbuild stopped waiting for the run to finish.",
            "started_at": values.get("started_at"),
            "ended_at": values.get("ended_at"),
            "log": text,
            "truncated": truncated,
            "wrote": wrote,
            "empty": nothing or None,
        },
    ).fetchone()
    assert row is not None
    return row


def _clone(
    conn: Conn, api: Any, env: dict[str, Any], run: dict[str, Any], clone: str, log_writer: process.RunLog
) -> None:
    """A fresh zero-copy clone of the environment's raw database for the pull request, so incremental flights carry on
    from the environment's state. A clone from an earlier commit is replaced; a database by that name that Duckbuild
    didn't make is never touched."""
    # Until it's made again, nothing has loaded it.
    made = conn.execute(
        "update pull_request_databases set flights_run_id = null where project_id = %s and pr_number = %s"
        " and environment_id = %s and name = %s returning 1",
        (env["project_id"], run["pr_number"], env["id"], clone),
    ).fetchone()
    if api.database_exists(clone):
        if not made:
            raise RunError(
                f"A database called {clone} exists that Duckbuild didn't make, so it can't be used."
            )
        api.drop_database(clone)
    database = env["raw_database"]
    if api.database_exists(database):
        api.clone(database, clone)
        log_writer.write(f"Cloned {database} as {clone}")
    else:
        api.create_database(clone)
        log_writer.write(f"Made {clone}: {database} doesn't exist yet, so there's nothing to clone")
    conn.execute(
        "insert into pull_request_databases (project_id, pr_number, environment_id, name, flights_run_id)"
        " values (%s, %s, %s, %s, %s) on conflict (project_id, pr_number, environment_id, name)"
        " do update set flights_run_id = excluded.flights_run_id",
        (env["project_id"], run["pr_number"], env["id"], clone, run["id"]),
    )


# Following runs


def follow(worker: Worker) -> None:
    """Start the flight runs people asked for, pass on cancels, and read new runs and their logs."""
    with worker.connect() as conn:
        envs = conn.execute(
            "select e.id, e.name, e.active, e.flight_check_minutes, s.sealed,"
            " exists (select 1 from flight_runs r join flights f on f.id = r.flight_id"
            "   where f.environment_id = e.id and (r.status in ('requested', 'pending', 'running')"
            "   or r.cancel_requested)"
            "   or exists (select 1 from flights f where f.environment_id = e.id"
            "   and f.delete_requested_by is not null)"
            "   or exists (select 1 from flights f where f.environment_id = e.id"
            f"   and f.motherduck_cron is distinct from ({WANTED_CRON}))) as busy,"
            # A job running as the same connection keeps its duckling awake, so a read then costs nothing more.
            " exists (select 1 from runs r join environments o on o.id = r.environment_id"
            "   where o.connection_id = e.connection_id and r.status = 'running')"
            " or exists (select 1 from flights f where f.environment_id = e.id and f.flight_id is not null"
            "   and (f.checked_at is null or f.older_runs_offset is not null)) as soon,"
            " array(select distinct f.motherduck_cron from flights f where f.environment_id = e.id"
            "   and f.motherduck_cron is not null) as crons,"
            " exists (select 1 from flights f where f.environment_id = e.id and f.motherduck_cron is not null) as armed"
            " from environments e join connections c on c.id = e.connection_id"
            " left join secrets s on s.id = c.token_secret_id"
            " where exists (select 1 from flights f where f.environment_id = e.id)"
            " order by e.id"
        ).fetchall()
        now = time.time()
        for env in envs:
            # An inactive environment's flights are only followed until their crons are cleared and runs end.
            if not env["active"]:
                if not (env["busy"] or env["armed"]):
                    continue
                env = {**env, "soon": True}  # Its crons are cleared within a minute, not at its next check.
            if not due(env, worker.flights_checked.get(env["id"]), now):
                continue
            locked = conn.execute(
                "select pg_try_advisory_lock(%s, %s) as ok", (LOCK_SPACE, env["id"])
            ).fetchone()
            if not (locked and locked["ok"]):
                continue
            try:
                worker.flights_checked[env["id"]] = now
                follow_environment(worker, conn, env)
            except RunError as e:
                log.warning("Couldn't follow the flights of %s: %s", env["name"], e)
                _fail_requests(conn, env["id"], str(e))
            finally:
                conn.execute("select pg_advisory_unlock(%s, %s)", (LOCK_SPACE, env["id"]))


def due(env: dict[str, Any], last: float | None, now: float) -> bool:
    """Whether an environment's flight runs are to be read now, given when they last were (Unix times)."""
    if last is None:
        return True
    gap = now - last
    if gap >= (
        BUSY_SECONDS if env["busy"] else AWAKE_SECONDS if env["soon"] else env["flight_check_minutes"] * 60
    ):
        return True
    return any(_scheduled_between(cron, last, now) for cron in env["crons"])


def _scheduled_between(cron: str, last: float, now: float) -> bool:
    """Whether a time to look for a run MotherDuck's schedule starts fell after the last read and by now."""
    for after in SCHEDULED_CHECKS:
        fires = schedules.next_run(cron, "UTC", datetime.fromtimestamp(last - after, UTC))
        if fires is not None and fires.timestamp() + after <= now:
            return True
    return False


def _fail_requests(conn: Conn, env_id: int, error: str) -> None:
    conn.execute(
        "update flight_runs r set status = 'error', error = %s, ended_at = now()"
        " from flights f where f.id = r.flight_id and f.environment_id = %s and r.status = 'requested'",
        (error, env_id),
    )
    conn.execute(
        "update flights set delete_requested_by = null, delete_error = %s"
        " where environment_id = %s and delete_requested_by is not null",
        (error, env_id),
    )


def remove_deleted(conn: Conn, api: Any, env: dict[str, Any]) -> None:
    """Delete from MotherDuck the flights people asked to, and forget each one that's in neither the repository nor
    the account any more. A running deploy may be bringing one back, so this waits for it."""
    missing = conn.execute(
        "select f.*, exists (select 1 from flights o where o.flight_id = f.flight_id and o.id <> f.id) as shared"
        " from flights f where f.environment_id = %(env)s and f.missing_since is not null"
        " and not exists (select 1 from runs r where r.environment_id = %(env)s and r.status = 'running'"
        "   and exists (select 1 from run_steps s where s.run_id = r.id and s.kind = 'deploy_flights'"
        "     and s.status in ('pending', 'running'))) order by f.id",
        {"env": env["id"]},
    ).fetchall()
    if not missing:
        return
    found = {str(f["flight_id"]) for f in api.list_flights()}
    for flight in missing:
        there = str(flight["flight_id"]) in found
        if there and flight["delete_requested_by"] is None:
            continue
        if (
            there and not flight["shared"]
        ):  # Another environment may have taken it over; then it's only forgotten.
            try:
                # MotherDuck's own history of it goes too, so whatever isn't here yet is read first.
                read_all_older_runs(conn, api, flight)
                api.delete(flight["flight_id"])
            except RunError as e:
                log.warning("Couldn't delete flight %s from MotherDuck: %s", flight["name"], e)
                conn.execute(
                    "update flights set delete_requested_by = null, delete_error = %s where id = %s",
                    (str(e), flight["id"]),
                )
                continue
        conn.execute("delete from flights where id = %s", (flight["id"],))
        if flight["delete_requested_by"] is None:
            audit.record(
                conn,
                None,
                "flight.remove",
                "flight",
                flight["id"],
                {"environment": env["id"], "name": flight["name"], "via": "motherduck"},
            )


def follow_environment(worker: Worker, conn: Conn, env: dict[str, Any]) -> None:
    token = worker._open_token(env)
    with worker.flight_api(token, worker.settings.work_dir) as api:
        try:
            remove_deleted(conn, api, env)
        except RunError as e:
            log.warning("Couldn't check %s for deleted flights: %s", env["name"], e)
        for request in conn.execute(
            "select r.id, f.flight_id, f.name from flight_runs r join flights f on f.id = r.flight_id"
            " where f.environment_id = %s and f.flight_id is not null and r.status = 'requested' order by r.id",
            (env["id"],),
        ).fetchall():
            try:
                started = run_values(api.run(request["flight_id"]))
            except RunError as e:
                conn.execute(
                    "update flight_runs set status = 'error', error = %s, ended_at = now() where id = %s",
                    (f"MotherDuck didn't start the run: {e}", request["id"]),
                )
                continue
            conn.execute(
                "update flight_runs set run_number = %(run_number)s, run_uuid = %(run_uuid)s, status = %(status)s,"
                " is_scheduled = %(is_scheduled)s, flight_version = %(flight_version)s,"
                " started_at = %(started_at)s, motherduck_flight_id = %(flight_id)s where id = %(id)s",
                {**started, "flight_id": request["flight_id"], "id": request["id"]},
            )
        for cancel in conn.execute(
            "select r.id, r.run_number, r.motherduck_flight_id as flight_id from flight_runs r"
            " join flights f on f.id = r.flight_id"
            " where f.environment_id = %s and r.cancel_requested and r.run_number is not null"
            " and r.motherduck_flight_id = f.flight_id",
            (env["id"],),
        ).fetchall():
            try:
                api.cancel(cancel["flight_id"], cancel["run_number"])
            except RunError as e:
                log.info("Couldn't cancel flight run %s: %s", cancel["id"], e)
            conn.execute("update flight_runs set cancel_requested = false where id = %s", (cancel["id"],))

        try:
            sync_schedules(conn, api, env)
        except RunError as e:
            log.warning("Couldn't keep the schedules of %s in step with MotherDuck: %s", env["name"], e)

        for flight in conn.execute(
            "select * from flights where environment_id = %s and flight_id is not null order by name",
            (env["id"],),
        ).fetchall():
            try:
                read_runs(worker, conn, api, flight, token)
            except RunError as e:
                log.warning("Couldn't read the runs of flight %s: %s", flight["name"], e)
                continue
            try:
                read_older_runs(conn, api, flight)
            except RunError as e:
                log.warning("Couldn't read the older runs of flight %s: %s", flight["name"], e)


def sync_schedules(conn: Conn, api: Any, env: dict[str, Any]) -> None:
    """Keep each flight's cron in MotherDuck in step with its schedule here.

    Three crons are compared: what MotherDuck fires now (none while its schedule is disabled there), what the
    schedule here wants (none while paused), and what the two last agreed on. Whichever side moved from the
    agreed one wins: a change here is written to MotherDuck, and one made in MotherDuck is taken in.
    """
    found = {str(f["flight_id"]): f for f in api.list_flights()}
    for flight in conn.execute(
        f"select f.id, f.name, f.flight_id, f.motherduck_cron, ({WANTED_CRON}) as wanted from flights f"
        " where f.environment_id = %s order by f.id",
        (env["id"],),
    ).fetchall():
        there = found.get(str(flight["flight_id"]))
        if there is None:
            continue  # Not in the account; a deploy brings it back, and its cron with it.
        cron = there.get("schedule_cron") or None
        disabled = str(there.get("schedule_status") or "").upper() == "DISABLED"
        fires = None if disabled else cron
        agreed, wanted = flight["motherduck_cron"], flight["wanted"]
        if fires == wanted:
            pass
        elif fires != agreed:
            _take_in(conn, flight, cron, fires)
        else:
            try:
                if cron and (disabled or wanted is None):
                    # Clearing is the only way to stop it; setting a cron again after that starts it afresh.
                    api.set_schedule(flight["flight_id"], "")
                if wanted:
                    api.set_schedule(flight["flight_id"], wanted)
            except RunError as e:
                log.warning("Couldn't set the schedule of flight %s in MotherDuck: %s", flight["name"], e)
                continue
            fires = wanted
        conn.execute("update flights set motherduck_cron = %s where id = %s", (fires, flight["id"]))


def _take_in(conn: Conn, flight: dict[str, Any], cron: str | None, fires: str | None) -> None:
    """Take in a change made to the flight's cron in MotherDuck: a new one becomes its schedule, a changed
    one replaces its times, and a cleared or disabled one pauses it. Recorded in the audit log under no one."""
    schedule = conn.execute("select * from flight_schedules where flight_id = %s", (flight["id"],)).fetchone()
    if schedule is None:
        if cron is None:
            return
        row = conn.execute(
            "insert into flight_schedules (flight_id, cron, enabled) values (%s, %s, %s) returning id",
            (flight["id"], cron, fires is not None),
        ).fetchone()
        assert row is not None
        conn.execute("update flights set remind_to_schedule = false where id = %s", (flight["id"],))
        audit.record(
            conn,
            None,
            "flight.schedule.take_in",
            "flight",
            flight["id"],
            {"schedule": row["id"], "cron": cron, "enabled": fires is not None, "via": "motherduck"},
        )
        return
    new_cron = cron or schedule["cron"]
    conn.execute(
        "update flight_schedules set cron = %s, enabled = %s where id = %s",
        (new_cron, fires is not None, schedule["id"]),
    )
    audit.record(
        conn,
        None,
        "flight.schedule.take_in",
        "flight",
        flight["id"],
        {
            "schedule": schedule["id"],
            "from": {"cron": schedule["cron"], "enabled": schedule["enabled"]},
            "to": {"cron": new_cron, "enabled": fires is not None},
            "via": "motherduck",
        },
    )


def run_values(row: dict[str, Any]) -> dict[str, Any]:
    exit_code = row.get("exit_code")
    return {
        "run_number": row["run_number"],
        "run_uuid": str(row["run_id"]) if row.get("run_id") else None,
        "status": flights.run_status(row.get("status"), exit_code),
        "is_scheduled": bool(row.get("is_scheduled")),
        "flight_version": row.get("flight_version"),
        "started_by": row.get("started_by_name"),
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "ended_at": row.get("ended_at") or row.get("cancelled_at"),
        "exit_code": exit_code,
    }


def read_runs(worker: Worker, conn: Conn, api: Any, flight: dict[str, Any], token: str) -> None:
    """Record the flight's newest runs. A run that has just finished gets its log, and may send an alert.

    The first time a flight is read, its history comes in without alerts: a failure from before Duckbuild
    deployed it isn't news.
    """
    first = flight["checked_at"] is None
    newest = api.runs(flight["flight_id"], RUNS_READ)
    for version in {r.get("flight_version") for r in newest}:
        keep_chart(conn, api, flight["flight_id"], version)
    for found in sorted(newest, key=lambda r: r["run_number"]):
        values = run_values(found)
        known = conn.execute(
            "select id, status from flight_runs where flight_id = %s and motherduck_flight_id = %s and run_number = %s",
            (flight["id"], flight["flight_id"], values["run_number"]),
        ).fetchone()
        if known and known["status"] in flights.FINISHED:
            continue
        # One Duckbuild started isn't history, even when it's the flight's first to be read.
        quiet = first and known is None
        row = conn.execute(
            "insert into flight_runs (flight_id, run_number, run_uuid, status, is_scheduled, flight_version,"
            " started_by, created_at, started_at, ended_at, exit_code)"
            " values (%(flight)s, %(run_number)s, %(run_uuid)s, %(status)s, %(is_scheduled)s, %(flight_version)s,"
            " %(started_by)s, coalesce(%(created_at)s, now()), %(started_at)s, %(ended_at)s, %(exit_code)s)"
            " on conflict on constraint flight_runs_number do update set run_uuid = excluded.run_uuid,"
            " status = excluded.status, is_scheduled = excluded.is_scheduled,"
            " flight_version = excluded.flight_version,"
            " started_by = coalesce(flight_runs.started_by, excluded.started_by),"
            " started_at = excluded.started_at, ended_at = excluded.ended_at, exit_code = excluded.exit_code"
            " returning id",
            {**values, "flight": flight["id"]},
        ).fetchone()
        assert row is not None
        if values["status"] not in flights.FINISHED:
            continue
        text, truncated = _read_log(api, flight["flight_id"], values["run_number"], [token])
        conn.execute(
            "update flight_runs set log = %s, log_truncated = %s where id = %s", (text, truncated, row["id"])
        )
        try:
            with conn.transaction():
                alerts.on_flight_run_finished(conn, row["id"], worker.settings.base_url, quiet=quiet)
        except Exception:
            log.exception("Couldn't evaluate alerts for flight run %s", row["id"])
        if (
            values["status"] == "succeeded"
            and not quiet
            and landings.watched(conn, flight["environment_id"], row["id"])
        ):
            land(conn, api, flight, row["id"], values, text, truncated)
    conn.execute("update flights set checked_at = now() where id = %s", (flight["id"],))


def read_older_runs(conn: Conn, api: Any, flight: dict[str, Any]) -> None:
    """Bring in a page of the flight's older runs, a page each check, until its history here goes back as far as
    MotherDuck's. Only finished runs come in, without logs, alerts or landings, and a run already known is left as
    it is. Runs that start in the meantime push older ones down, so a page may overlap the one before, but never
    skips a run."""
    offset = flight["older_runs_offset"]
    if offset is None:
        return
    page = api.runs(flight["flight_id"], OLDER_RUNS_READ, offset)
    for found in page:
        values = run_values(found)
        if values["status"] not in flights.FINISHED:
            continue
        conn.execute(
            "insert into flight_runs (flight_id, run_number, run_uuid, status, is_scheduled, flight_version,"
            " started_by, created_at, started_at, ended_at, exit_code)"
            " values (%(flight)s, %(run_number)s, %(run_uuid)s, %(status)s, %(is_scheduled)s, %(flight_version)s,"
            " %(started_by)s, coalesce(%(created_at)s, now()), %(started_at)s, %(ended_at)s, %(exit_code)s)"
            " on conflict on constraint flight_runs_number do nothing",
            {**values, "flight": flight["id"]},
        )
    more = len(page) == OLDER_RUNS_READ
    conn.execute(
        "update flights set older_runs_offset = %s where id = %s",
        (offset + len(page) if more else None, flight["id"]),
    )


def read_all_older_runs(conn: Conn, api: Any, flight: dict[str, Any]) -> None:
    """Read the rest of a flight's older runs at once, before it's deleted."""
    while flight["older_runs_offset"] is not None:
        read_older_runs(conn, api, flight)
        row = conn.execute("select older_runs_offset from flights where id = %s", (flight["id"],)).fetchone()
        flight = {**flight, "older_runs_offset": row["older_runs_offset"] if row else None}


# Flights a move left in their old account


def follow_left_behind(worker: Worker) -> None:
    """Clear the schedules of flights that moved away, finish reading the runs they made, and delete the ones
    people asked to. They belong to their connection, since their environment may be gone."""
    with worker.connect() as conn:
        waiting = conn.execute(
            "select l.*, s.sealed from left_behind_flights l join connections c on c.id = l.connection_id"
            " left join secrets s on s.id = c.token_secret_id"
            " where l.unscheduled_at is null or l.delete_requested_by is not null or l.older_runs_offset is not null"
            " or exists (select 1 from flight_runs r where r.motherduck_flight_id = l.flight_id"
            "   and r.status in ('requested', 'pending', 'running')) order by l.connection_id, l.id"
        ).fetchall()
        now = time.monotonic()
        for connection_id in dict.fromkeys(r["connection_id"] for r in waiting):
            last = worker.left_behind_checked.get(connection_id)
            mine = [r for r in waiting if r["connection_id"] == connection_id]
            urgent = any(r["unscheduled_at"] is None or r["delete_requested_by"] for r in mine)
            if last is not None and now - last < (BUSY_SECONDS if urgent else AWAKE_SECONDS):
                continue
            locked = conn.execute(
                "select pg_try_advisory_lock(%s, %s) as ok", (LEFT_LOCK_SPACE, connection_id)
            ).fetchone()
            if not (locked and locked["ok"]):
                continue
            worker.left_behind_checked[connection_id] = now
            try:
                token = worker._open_token(mine[0])
                with worker.flight_api(token, worker.settings.work_dir) as api:
                    there = {str(f["flight_id"]): f for f in api.list_flights()}
                    for left in mine:
                        _settle_left_behind(conn, api, left, there.get(str(left["flight_id"])), token)
            except RunError as e:
                log.warning("Couldn't settle the flights moved from connection %s: %s", connection_id, e)
                _fail_left_behind(conn, [r["id"] for r in mine], str(e))
            finally:
                conn.execute("select pg_advisory_unlock(%s, %s)", (LEFT_LOCK_SPACE, connection_id))


def _fail_left_behind(conn: Conn, ids: list[int], error: str) -> None:
    conn.execute(
        "update left_behind_flights set delete_requested_by = null, delete_error = %s"
        " where id = any(%s) and delete_requested_by is not null",
        (error, ids),
    )


def _settle_left_behind(
    conn: Conn, api: Any, left: dict[str, Any], there: dict[str, Any] | None, token: str
) -> None:
    if there is None:
        # Deleted in MotherDuck. Nothing more can be read about it.
        conn.execute(
            "update flight_runs set status = 'error', ended_at = now(), error = %s"
            " where motherduck_flight_id = %s and status in ('requested', 'pending', 'running')",
            ("The flight was deleted from MotherDuck.", left["flight_id"]),
        )
        conn.execute("delete from left_behind_flights where id = %s", (left["id"],))
        return
    try:
        if left["unscheduled_at"] is None:
            if there.get("schedule_cron"):
                api.set_schedule(left["flight_id"], "")
            conn.execute("update left_behind_flights set unscheduled_at = now() where id = %s", (left["id"],))
        offset = left["older_runs_offset"]
        _take_in_left_runs(conn, api, left, api.runs(left["flight_id"], RUNS_READ), token)
        while offset is not None:
            page = api.runs(left["flight_id"], OLDER_RUNS_READ, offset)
            _take_in_left_runs(conn, api, left, page, token)
            offset = offset + len(page) if len(page) == OLDER_RUNS_READ else None
            conn.execute(
                "update left_behind_flights set older_runs_offset = %s where id = %s", (offset, left["id"])
            )
        if left["delete_requested_by"] is None:
            return
        api.delete(left["flight_id"])
        conn.execute("delete from left_behind_flights where id = %s", (left["id"],))
    except RunError as e:
        log.warning("Couldn't settle %s, which moved to another environment: %s", left["name"], e)
        _fail_left_behind(conn, [left["id"]], str(e))


def _take_in_left_runs(
    conn: Conn, api: Any, left: dict[str, Any], page: list[dict[str, Any]], token: str
) -> None:
    """Record runs the flight made before it moved, with the environment they ran in. They're history: they send no
    alerts and never land. One Duckbuild knew as going gets its end and its log."""
    for found in page:
        values = {**run_values(found), "left": left["flight_id"], "flight": left["moved_flight_id"]}
        done = values["status"] in flights.FINISHED
        known = conn.execute(
            "select id, status from flight_runs where motherduck_flight_id = %(left)s"
            " and run_number = %(run_number)s",
            values,
        ).fetchall()
        for row in known:
            if row["status"] in flights.FINISHED:
                continue
            log_text, truncated = (
                _read_log(api, left["flight_id"], values["run_number"], [token]) if done else (None, False)
            )
            conn.execute(
                "update flight_runs set status = %(status)s, started_at = %(started_at)s, ended_at = %(ended_at)s,"
                " exit_code = %(exit_code)s, log = coalesce(%(log)s, log), log_truncated = %(truncated)s"
                " where id = %(id)s",
                {**values, "id": row["id"], "log": log_text, "truncated": truncated},
            )
        if known or not done:
            continue
        conn.execute(
            "insert into flight_runs (flight_id, project_id, flight_name, environment_name, environment_slug,"
            " motherduck_flight_id, run_number, run_uuid, status, is_scheduled, flight_version, started_by,"
            " created_at, started_at, ended_at, exit_code)"
            " values (%(flight)s, %(project)s, %(name)s, %(env_name)s, %(env_slug)s, %(left)s, %(run_number)s,"
            " %(run_uuid)s, %(status)s, %(is_scheduled)s, %(flight_version)s, %(started_by)s,"
            " coalesce(%(created_at)s, now()), %(started_at)s, %(ended_at)s, %(exit_code)s)",
            {
                **values,
                "project": left["project_id"],
                "name": left["name"],
                "env_name": left["environment_name"],
                "env_slug": left["environment_slug"],
            },
        )


def _read_log(api: Any, flight_id: Any, run_number: int, secrets: list[str]) -> tuple[str, bool]:
    """A finished run's log, as it's kept."""
    try:
        lines = api.logs(flight_id, run_number, flights.LOG_LINES + 1)
    except RunError as e:
        lines = [f"Duckbuild couldn't read this run's log: {e}"]
    return kept_log(lines, secrets)


def kept_log(lines: list[str], secrets: list[str]) -> tuple[str, bool]:
    """A log's last lines with secrets masked, and whether there were more."""
    text = "\n".join(lines[-flights.LOG_LINES :])
    for secret in secrets:
        text = text.replace(secret, "****")
    return text, len(lines) > flights.LOG_LINES


def keep_chart(conn: Conn, api: Any, flight_id: Any, version: int | None) -> None:
    """Keep a flight version's chart, once, for the pages of the runs it makes."""
    if (
        version is None
        or conn.execute(
            "select 1 from flight_charts where flight_id = %s and version = %s", (flight_id, version)
        ).fetchone()
    ):
        return
    try:
        chart = (api.version(flight_id, version).get("metadata") or {}).get("chart") or ""
    except RunError as e:
        log.info("Couldn't read the chart of version %s of flight %s: %s", version, flight_id, e)
        return
    conn.execute(
        "insert into flight_charts (flight_id, version, chart) values (%s, %s, %s) on conflict do nothing",
        (flight_id, version, chart),
    )


def _wrote(
    api: Any, flight_id: Any, name: str, run_uuid: str | None, log_text: str, truncated: bool, database: str
) -> tuple[list[str] | None, list[str]]:
    """The tables a run wrote (None when that can't be told), and those of them it said got no rows."""
    # A truncated log may have lost some of its effects, so it only counts when it's whole.
    wrote = None if truncated else landings.effects(log_text, database)
    if wrote is None and run_uuid:
        try:
            wrote = landings.written(api.queries(flight_id, run_uuid), database)
        except RunError as e:
            log.info("Couldn't read the queries of %s's run %s: %s", name, run_uuid, e)
    # Row counts come only from the effects: a table the queries wrote may have got rows.
    nothing = [t for t in landings.empty(log_text, database) if t in wrote] if wrote and not truncated else []
    return wrote, nothing


def land(
    conn: Conn,
    api: Any,
    flight: dict[str, Any],
    flight_run_id: int,
    values: dict[str, Any],
    log_text: str,
    truncated: bool,
) -> None:
    """A flight that a job builds from succeeded: note which tables it wrote and publish them to the share's
    readers. Once they're published, it has landed."""
    env = conn.execute(
        "select e.raw_database, s.name as share_name, s.update_mode from environments e"
        " left join environment_shares s on s.environment_id = e.id and s.managed and s.removed_at is null"
        "   and s.database_name = e.raw_database"
        " where e.id = %s order by s.id desc limit 1",
        (flight["environment_id"],),
    ).fetchone()
    assert env is not None
    database = env["raw_database"]
    wrote, nothing = _wrote(
        api, flight["flight_id"], flight["name"], values["run_uuid"], log_text, truncated, database
    )
    wrote = landings.in_database(wrote, database)
    nothing = landings.in_database(nothing, database)
    try:
        log.info(
            "%s for %s's run %s",
            api.publish(database, env["share_name"], env["update_mode"]),
            flight["name"],
            values["run_number"],
        )
    except RunError as e:
        log.warning("Couldn't publish %s's new data to the share's readers: %s", flight["name"], e)
    conn.execute(
        "update flight_runs set wrote = %s, empty = %s, landed_at = now() where id = %s",
        (wrote, nothing or None, flight_run_id),
    )
