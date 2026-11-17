"""Schedule arithmetic: cron in a time zone, the schedule builder, and blackout windows.

A schedule is always stored as a cron expression in a time zone. The builder
turns simple choices (daily at a time, every few hours or minutes, on chosen
days) into one; people who know cron type it instead.

Pure functions, shared by the web app (to show the next run) and the scheduler.
"""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from cronsim import CronSim, CronSimError

DAY_SETS = {"every_day": "Every day", "weekdays": "Weekdays", "weekends": "Weekends"}
# Cron day-of-week numbers, Monday first as people read a week.
WEEKDAYS = (("1", "Mon"), ("2", "Tue"), ("3", "Wed"), ("4", "Thu"), ("5", "Fri"), ("6", "Sat"), ("0", "Sun"))
HOUR_STEPS = (1, 2, 3, 4, 6, 8, 12)
MINUTE_STEPS = (5, 10, 15, 20, 30)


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


def next_run(expr: str, timezone: str, after: datetime) -> datetime | None:
    """The first time after `after` that matches the cron in its zone."""
    try:
        return next(iter(CronSim(expr, after.astimezone(zone(timezone)))))
    except StopIteration, CronSimError:
        return None


FREQUENCIES = {
    "minutes": "Every few minutes",
    "hourly": "Hourly",
    "daily": "Daily",
    "weekdays": "Weekdays",
    "weekly": "Weekly",
    "monthly": "Monthly",
    "cron": "Custom (cron)",
}


def build_cron(form: dict[str, str], days: list[str]) -> str:
    """A cron expression from the frequency picker and its options. Raises ScheduleError if they don't make one."""
    every = form.get("every", "daily")
    if every == "cron":
        return validate_cron(form.get("cron", ""))
    if every not in FREQUENCIES:
        raise ScheduleError("Choose how often.")

    if every in ("daily", "weekdays", "weekly", "monthly"):
        try:
            at = time.fromisoformat(form.get("at", ""))
        except ValueError:
            raise ScheduleError("Enter a time, e.g. 06:00.") from None
        if every == "daily":
            return f"{at.minute} {at.hour} * * *"
        if every == "weekdays":
            return f"{at.minute} {at.hour} * * 1-5"
        if every == "monthly":
            day = _number(form.get("day_of_month", ""), 1, 28, "Choose a day of the month from 1 to 28.")
            return f"{at.minute} {at.hour} {day} * *"
        return f"{at.minute} {at.hour} * * {_dow(days)}"

    # Hourly and every few minutes can be limited to some hours and days.
    start, end = _hour(form.get("from_hour", "0")), _hour(form.get("to_hour", "23"))
    if start > end:
        raise ScheduleError("The hours must start before they end. Use two schedules to run past midnight.")
    hours = "*" if (start, end) == (0, 23) else f"{start}-{end}"
    dow = _dow(days)
    if every == "hourly":
        step = _choice(form.get("hour_step", "1"), HOUR_STEPS, "Choose how many hours apart.")
        minute = _number(form.get("minute", "0"), 0, 59, "Choose a minute past the hour, 0 to 59.")
        return f"{minute} {hours}{'' if step == 1 else f'/{step}'} * * {dow}"
    step = _choice(form.get("minute_step", ""), MINUTE_STEPS, "Choose how many minutes apart.")
    return f"*/{step} {hours} * * {dow}"


def _dow(days: list[str]) -> str:
    chosen = sorted({d for d in days if d in dict(WEEKDAYS)}, key=lambda d: (d == "0", d))
    if not chosen:
        raise ScheduleError("Choose at least one day.")
    return "*" if len(chosen) == 7 else ",".join(chosen)


def _number(value: str, low: int, high: int, message: str) -> int:
    if not value.strip().isdigit() or not low <= int(value) <= high:
        raise ScheduleError(message)
    return int(value)


def _hour(value: str) -> int:
    return _number(value, 0, 23, "Hours run from 0 to 23.")


def _choice(value: str, allowed: tuple[int, ...], message: str) -> int:
    if not value.isdigit() or int(value) not in allowed:
        raise ScheduleError(message)
    return int(value)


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
