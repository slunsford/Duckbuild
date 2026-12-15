"""How often jobs run a flight: at most once in each fixed period, so an hourly job can load one source every run and
another once a day, and build only what's downstream of what ran.

Periods are fixed rather than counted from the last run, which would drift: with an hourly job, a daily flight that
finished at 06:00:30 isn't a day old at 06:00:10 the next morning, and would slip an hour each day. A flight is due
when no run of it has succeeded since its current period started.
"""

from datetime import date, datetime, time, timedelta
from typing import Any

from duckbuild import schedules
from duckbuild.db import Conn

HOURS = {"1h": 1, "2h": 2, "3h": 3, "4h": 4, "6h": 6, "8h": 8, "12h": 12, "daily": 24, "weekly": 168}
LABELS = {
    "": "Every Run",
    "1h": "Every Hour",
    **{key: f"Every {hours} Hours" for key, hours in HOURS.items() if 1 < hours < 24},
    "daily": "Daily",
    "weekly": "Weekly",
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class CadenceError(ValueError):
    pass


def check(cadence: str | None, from_hour: int, weekday: int, timezone: str) -> None:
    """Raises CadenceError for a cadence that can't be kept."""
    if cadence is not None and cadence not in HOURS:
        raise CadenceError(f"Choose one of: {', '.join(['every_run', *HOURS])}.")
    if not 0 <= from_hour <= 23:
        raise CadenceError("Start from an hour, 0 to 23.")
    if not 0 <= weekday <= 6:
        raise CadenceError("Start on a day of the week, 0 (Monday) to 6.")
    try:
        schedules.zone(timezone)
    except schedules.ScheduleError as e:
        raise CadenceError(str(e)) from None


def period_start(cadence: str, from_hour: int, weekday: int, timezone: str, now: datetime) -> datetime:
    """When the period `now` falls in started: the latest of the cadence's starting times, in its time zone."""
    zone = schedules.zone(timezone)
    local = now.astimezone(zone)

    def at(day: date, hour: int) -> datetime:
        return datetime.combine(day, time(hour), tzinfo=zone)

    if cadence == "weekly":
        start = at(local.date() - timedelta(days=(local.weekday() - weekday) % 7), from_hour)
        return start if start <= local else start - timedelta(days=7)
    step = HOURS[cadence]
    hours = sorted({(from_hour + k * step) % 24 for k in range(24 // step)})
    for day in (local.date(), local.date() - timedelta(days=1)):
        for hour in reversed(hours):
            if (start := at(day, hour)) <= local:
                return start
    raise AssertionError("a period starts every day")


def next_period(cadence: str, from_hour: int, weekday: int, timezone: str, now: datetime) -> datetime:
    """When the period after the one `now` falls in starts."""
    start = period_start(cadence, from_hour, weekday, timezone, now)
    # Wall-clock arithmetic in the cadence's zone, so a period still starts at its hour across a clock change.
    return start + timedelta(hours=HOURS[cadence])


def describe(flight: dict[str, Any], *, sentence: bool = False) -> str:
    """The cadence in words, e.g. Daily from 06:00 (Europe/London), or in a sentence, daily from 06:00 (…)."""
    cadence = flight.get("cadence")
    if not cadence:
        return "every run" if sentence else "Every Run"
    when = f"{flight['cadence_from']:02d}:00"
    if cadence == "weekly":
        when = f"{WEEKDAYS[flight['cadence_weekday']]} {when}"
    label = LABELS[cadence].lower() if sentence else LABELS[cadence]
    return f"{label} from {when} ({schedules.zone_label(flight['cadence_timezone'])})"


def not_due(conn: Conn, flights: list[dict[str, Any]], now: datetime) -> dict[int, datetime]:
    """The flights that have already run in their current period, each with when that run started. A failed run
    doesn't count, nor one of a flight before it moved to another account, nor one from before its raw data moved."""
    found: dict[int, datetime] = {}
    for flight in flights:
        if not flight.get("cadence"):
            continue
        since = period_start(
            flight["cadence"],
            flight["cadence_from"],
            flight["cadence_weekday"],
            flight["cadence_timezone"],
            now,
        )
        row = conn.execute(
            "select max(coalesce(r.started_at, r.created_at)) as at from flight_runs r"
            " where r.flight_id = %s and r.status = 'succeeded' and r.motherduck_flight_id = %s"
            " and coalesce(r.started_at, r.created_at) >= %s and (%s::timestamptz is null or r.created_at >= %s)",
            (flight["id"], flight["flight_id"], since, flight.get("raw_since"), flight.get("raw_since")),
        ).fetchone()
        if row and row["at"]:
            found[flight["id"]] = row["at"]
    return found
