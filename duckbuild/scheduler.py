"""The scheduler: starts jobs on their schedules, on Duckbuild's own clock.

Schedules are claimed with row locks, so running more than one scheduler is
safe. After downtime a schedule fires once, not once per missed interval.
Every trigger and every skipped trigger goes to the trigger log with its reason.
"""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

from psycopg.rows import dict_row

from duckbuild import db, landings, reconcile, runs, schedules
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

TICK_SECONDS = 15.0
# Firing later than this after the due time counts as late and is noted in the log.
LATE_AFTER = timedelta(minutes=2)
# How often each project is compared with MotherDuck, so changes made there directly show up as drift.
DRIFT_EVERY = timedelta(hours=6)


def _fmt(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


class Scheduler:
    def __init__(self, settings: Settings, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.settings = settings
        self.now = now

    def connect(self) -> Conn:
        return Conn.connect(self.settings.database_url, autocommit=True, row_factory=dict_row)

    def tick(self, conn: Conn) -> int:
        """Fire every due job and flight schedule. Returns how many were handled."""
        now = self.now()
        self.fill_next_times(conn, now)
        handled = 0
        with conn.transaction():
            due = conn.execute(
                "select s.*, j.enabled as job_enabled, j.name as job_name, j.environment_id, j.landed_only,"
                " j.other_sources"
                " from job_schedules s join jobs j on j.id = s.job_id"
                " where s.enabled and not j.schedules_paused and s.next_run_at <= %s"
                " order by s.next_run_at for update of s skip locked",
                (now,),
            ).fetchall()
            for schedule in due:
                self.fire(conn, schedule, now)
                handled += 1
        return handled + self.fire_flights(conn, now)

    def fire_flights(self, conn: Conn, now: datetime) -> int:
        """Start flights whose schedules are due. Like a job, a flight isn't started again while a run of it is
        still starting or going, and after downtime a missed time runs once."""
        handled = 0
        with conn.transaction():
            due = conn.execute(
                "select s.*, f.name, f.missing_since from flight_schedules s join flights f on f.id = s.flight_id"
                " where s.enabled and f.flight_id is not null and not s.in_motherduck and s.next_run_at <= %s order by s.next_run_at for update of s skip locked",
                (now,),
            ).fetchall()
            for schedule in due:
                busy = conn.execute(
                    "select run_number from flight_runs where flight_id = %s"
                    " and status in ('requested', 'pending', 'running') limit 1",
                    (schedule["flight_id"],),
                ).fetchone()
                if blackout := self._blackout(
                    conn, "flight_blackouts", "flight_id", schedule["flight_id"], now
                ):
                    log.info(
                        "Flight schedule %s for %s: skipped, inside the blackout window %s",
                        schedule["id"],
                        schedule["name"],
                        blackout.label(),
                    )
                elif busy:
                    log.info(
                        "Flight schedule %s for %s: skipped, a run is still going",
                        schedule["id"],
                        schedule["name"],
                    )
                else:
                    conn.execute(
                        "insert into flight_runs (flight_id, trigger, schedule_id, started_by)"
                        " values (%s, 'schedule', %s, 'Schedule')",
                        (schedule["flight_id"], schedule["id"]),
                    )
                    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
                    log.info("Flight schedule %s for %s: started", schedule["id"], schedule["name"])
                conn.execute(
                    "update flight_schedules set next_run_at = %s, last_fired_at = %s where id = %s",
                    (schedules.next_run(schedule["cron"], schedule["timezone"], now), now, schedule["id"]),
                )
                handled += 1
        return handled

    def check_drift(self, conn: Conn) -> int:
        """Queue a drift check for every project with a token to read with that hasn't been read lately.

        A check only reads and plans; applying a plan always takes a person. Returns how many were queued.
        """
        due = conn.execute(
            "select p.id from projects p"
            " where exists (select 1 from environments e join connections c on c.id = e.connection_id"
            "               where e.project_id = p.id and c.token_secret_id is not null)"
            " and not exists (select 1 from reconcile_plans r where r.project_id = p.id and r.requested_at > %s)",
            (self.now() - DRIFT_EVERY,),
        ).fetchall()
        return sum(reconcile.request(conn, row["id"], "drift", None) is not None for row in due)

    def fill_next_times(self, conn: Conn, now: datetime) -> None:
        for s in conn.execute(
            "select s.id, s.cron, s.timezone from job_schedules s join jobs j on j.id = s.job_id"
            " where s.enabled and not j.schedules_paused and s.next_run_at is null"
        ).fetchall():
            conn.execute(
                "update job_schedules set next_run_at = %s where id = %s and next_run_at is null",
                (schedules.next_run(s["cron"], s["timezone"], now), s["id"]),
            )

    def fire(self, conn: Conn, schedule: dict[str, Any], now: datetime) -> None:
        due_at: datetime = schedule["next_run_at"]
        notes = []
        if now - due_at > LATE_AFTER:
            missed = self._count_missed(schedule, due_at, now)
            notes.append(
                f"Due at {_fmt(due_at)}; started late"
                + (f", running once for {missed} missed times" if missed > 1 else "")
                + "."
            )

        outcome, reason, run_id = "queued", None, None
        if not schedule["job_enabled"]:
            outcome, reason = "skipped", "The job is disabled."
        elif blackout := self._blackout(conn, "job_blackouts", "job_id", schedule["job_id"], now):
            outcome, reason = "skipped", f"Inside the blackout window {blackout.label()}."
        elif active := conn.execute(
            "select id, status::text as status from runs"
            " where job_id = %s and status in ('queued', 'running')"
            " order by id limit 1",
            (schedule["job_id"],),
        ).fetchone():
            outcome, reason = "skipped", f"The previous run, #{active['id']}, is still {active['status']}."
        elif (
            schedule["landed_only"]
            and not schedule["other_sources"]
            and not landings.anything_landed(
                conn, {"id": schedule["job_id"], "environment_id": schedule["environment_id"]}, now
            )
        ):
            outcome, reason = "skipped", "Nothing has landed since its last successful run."
        else:
            run_id = runs.enqueue_job(conn, schedule["job_id"], "schedule")

        reason = " ".join(filter(None, [reason, *notes])) or None
        conn.execute(
            "insert into trigger_log (job_id, schedule_id, kind, due_at, outcome, reason, run_id)"
            " values (%s, %s, 'schedule', %s, %s, %s, %s)",
            (schedule["job_id"], schedule["id"], due_at, outcome, reason, run_id),
        )
        conn.execute(
            "update job_schedules set next_run_at = %s, last_fired_at = %s where id = %s",
            (
                schedules.next_run(schedule["cron"], schedule["timezone"], now),
                now,
                schedule["id"],
            ),
        )
        log.info(
            "Schedule %s for %s: %s%s",
            schedule["id"],
            schedule["job_name"],
            outcome,
            f" ({reason})" if reason else "",
        )

    def _blackout(
        self, conn: Conn, table: LiteralString, column: LiteralString, owner_id: int, moment: datetime
    ) -> schedules.Blackout | None:
        """The first of a job's or a flight's blackout windows that covers the moment, if any does."""
        for row in conn.execute(
            f"select timezone, days::text as days, starts_at, ends_at from {table} where {column} = %s",
            (owner_id,),
        ).fetchall():
            blackout = schedules.Blackout(**row)
            if blackout.covers(moment):
                return blackout
        return None

    def _count_missed(
        self, schedule: dict[str, Any], due_at: datetime, now: datetime, limit: int = 1000
    ) -> int:
        count, moment = 0, due_at - timedelta(seconds=1)
        while count < limit:
            moment = schedules.next_run(schedule["cron"], schedule["timezone"], moment)
            if moment is None or moment >= now:
                break
            count += 1
        return count

    def run_forever(self) -> None:
        log.info("Scheduler started")
        while True:
            try:
                with self.connect() as conn:
                    while True:
                        db.check_schema(conn)
                        self.tick(conn)
                        self.check_drift(conn)
                        time.sleep(TICK_SECONDS)
            except db.SchemaChanged:
                raise
            except Exception:
                log.exception("Scheduler tick failed; retrying shortly")
                time.sleep(TICK_SECONDS)


def main(settings: Settings) -> None:
    Scheduler(settings).run_forever()
