"""Schedule arithmetic: cron in a time zone, day sets and blackout windows.

Pure functions, shared by the web app (to show the next run) and the scheduler.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from cronsim import CronSim, CronSimError

DAY_SETS = {"every_day": "Every day", "weekdays": "Weekdays", "weekends": "Weekends"}


class ScheduleError(ValueError):
    pass


@cache
def timezones() -> list[str]:
    return sorted(available_timezones())


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        raise ScheduleError(f"Unknown time zone {name}.") from None


def day_matches(days: str, moment: datetime) -> bool:
    weekend = moment.weekday() >= 5
    return days == "every_day" or (days == "weekends") == weekend


def validate_cron(expr: str) -> str:
    expr = " ".join(expr.split())
    if len(expr.split()) != 5:
        raise ScheduleError("Use five fields: minute hour day-of-month month day-of-week.")
    try:
        CronSim(expr, datetime(2026, 1, 1))
    except CronSimError as e:
        raise ScheduleError(f"Not a valid cron expression: {e}.") from None
    return expr


def describe(expr: str) -> str:
    try:
        return CronSim(expr, datetime(2026, 1, 1)).explain()
    except Exception:
        return expr


def next_run(expr: str, timezone: str, days: str, after: datetime) -> datetime | None:
    """The first time after `after` that matches the cron in its zone and falls on the day set."""
    local = after.astimezone(zone(timezone))
    for i, candidate in enumerate(CronSim(expr, local)):
        if day_matches(days, candidate):
            return candidate
        if i > 5000:
            return None
    return None


@dataclass(frozen=True)
class Blackout:
    timezone: str
    days: str
    starts_at: time
    ends_at: time

    def covers(self, moment: datetime) -> bool:
        local = moment.astimezone(zone(self.timezone))
        clock = local.time().replace(tzinfo=None)
        if self.starts_at < self.ends_at:
            return day_matches(self.days, local) and self.starts_at <= clock < self.ends_at
        # Past midnight: the late part belongs to today, the early part to the day it started.
        if clock >= self.starts_at:
            return day_matches(self.days, local)
        if clock < self.ends_at:
            return day_matches(self.days, local - timedelta(days=1))
        return False

    def label(self) -> str:
        return f"{DAY_SETS[self.days]} {self.starts_at:%H:%M}–{self.ends_at:%H:%M} {self.timezone}"
