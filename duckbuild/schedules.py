"""Schedule arithmetic: cron in a time zone, the schedule builder, and blackout windows.

A schedule is always stored as a cron expression in a time zone. The builder
turns simple choices (daily at a time, every few hours or minutes, on chosen
days) into one; people who know cron type it instead.

Pure functions, shared by the web app (to show the next run) and the scheduler.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import cache
from importlib import resources
from itertools import pairwise
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from cronsim import CronSim, CronSimError

DAY_SETS = {"every_day": "Every Day", "weekdays": "Weekdays", "weekends": "Weekends"}
# Cron day-of-week numbers, Monday first as people read a week.
WEEKDAYS = (("1", "Mon"), ("2", "Tue"), ("3", "Wed"), ("4", "Thu"), ("5", "Fri"), ("6", "Sat"), ("0", "Sun"))
HOUR_STEPS = (1, 2, 3, 4, 6, 8, 12)
MINUTE_STEPS = (5, 10, 15, 20, 30)


class ScheduleError(ValueError):
    pass


@cache
def _picker_names() -> list[str]:
    """The zones a picker offers: tzdata's zone.tab, one region/city zone for each place, plus UTC.

    It leaves out old aliases (US/Eastern, Asia/Calcutta) and POSIX-style names (EST5EDT, and Etc/GMT+5,
    which is five hours behind UTC), which still work if typed or stored but only crowd a list.
    """
    try:
        table = (resources.files("tzdata.zoneinfo") / "zone.tab").read_text()
    except ModuleNotFoundError, FileNotFoundError:
        return sorted(available_timezones())
    names = {line.split("\t")[2] for line in table.splitlines() if line and not line.startswith("#")}
    return sorted(names | {"UTC"})


class Zone(NamedTuple):
    """A time zone as the picker offers it."""

    name: str
    label: str
    offset: str
    # Its abbreviation now (EST, IST), or "" where tzdata has only a number for it.
    abbreviation: str
    # Every abbreviation it uses through the year, so EST finds New York in July as well.
    abbreviations: tuple[str, ...]


def timezones(now: datetime | None = None) -> list[Zone]:
    """The picker's time zones, west to east by their offset from UTC now, so daylight saving counts."""
    return _timezones((now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0))


def _abbreviation(name: str, moment: datetime) -> str:
    """The zone's abbreviation at that moment. tzdata gives a number (+0530) where a place has no letters in use."""
    abbreviation = moment.astimezone(ZoneInfo(name)).tzname() or ""
    return abbreviation if abbreviation.isalpha() else ""


@cache
def _timezones(hour: datetime) -> list[Zone]:
    def offset(name: str) -> timedelta:
        return hour.astimezone(ZoneInfo(name)).utcoffset() or timedelta()

    seasons = (hour.replace(month=1, day=15), hour.replace(month=7, day=15))

    def zone_for(delta: timedelta, name: str) -> Zone:
        now = _abbreviation(name, hour)
        year = [a for a in (now, *(_abbreviation(name, m) for m in seasons)) if a]
        return Zone(name, zone_label(name), _offset_label(delta), now, tuple(dict.fromkeys(year)))

    return [zone_for(delta, name) for delta, name in sorted((offset(name), name) for name in _picker_names())]


def zone_label(name: str) -> str:
    """A zone's name as people read it: America/New York, not America/New_York."""
    return name.replace("_", " ")


def _offset_label(delta: timedelta) -> str:
    """Hours from UTC, short, like +0, +5:30, or 5 behind written with a typographic minus sign."""
    minutes = int(delta.total_seconds()) // 60
    sign = "−" if minutes < 0 else "+"
    hours, rest = divmod(abs(minutes), 60)
    return f"{sign}{hours}" + (f":{rest:02d}" if rest else "")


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


def describe(expr: str, at: str = "at") -> str:
    """A cron in a few words: Weekdays at 05:20 and 17:20. `at` is the word before its times, such as "by"."""
    try:
        return _short(expr, at)
    except ValueError:
        pass
    try:
        text = CronSim(expr, datetime(2026, 1, 1)).explain()
    except Exception:
        return expr
    return f"{at.capitalize()} {text[3:]}" if text.startswith("At ") else text


# More times a day than this are said as how often, between the first and the last.
_TIMES_LISTED = 6


def _short(expr: str, at: str) -> str:
    """Raises ValueError for a cron that has no short form, such as one in chosen months."""
    minute, hour, dom, month, dow = expr.split()
    if month != "*" or (dom != "*" and dow != "*"):
        raise ValueError(expr)
    minutes, hours = _field_values(minute, 0, 59), _field_values(hour, 0, 23)
    if dom != "*":
        days = f"Monthly on day {int(dom)}"
    else:
        chosen = {d % 7 for d in _field_values(dow, 0, 7)}
        names = [name for number, name in WEEKDAYS if int(number) in chosen]
        named = {
            7: "Daily",
            5: "Weekdays" if not chosen & {0, 6} else "",
            2: "Weekends" if chosen == {0, 6} else "",
        }
        days = named.get(len(chosen)) or _and(names)

    times = [f"{h:02d}:{m:02d}" for h in hours for m in minutes]
    if len(times) <= _TIMES_LISTED:
        return f"{days} {at} {_and(times)}"
    span = f", {times[0]}–{times[-1]}"
    if len(minutes) == 1:
        step = _step(hours)
        often = "every hour" if step == 1 else f"every {step} hours"
        if len(hours) == 24:
            span = f" at :{minutes[0]:02d}"
    else:
        step = _step(minutes)
        # The same gap has to carry over from one hour to the next.
        if step * len(minutes) != 60 or (len(hours) > 1 and _step(hours) != 1):
            raise ValueError(expr)
        often = "every minute" if step == 1 else f"every {step} minutes"
        if len(hours) == 24:
            span = ""
    return (often.capitalize() if days == "Daily" else f"{days} {often}") + span


def _step(values: list[int]) -> int:
    """The gap between evenly spaced values. Raises ValueError if they aren't."""
    gaps = {b - a for a, b in pairwise(values)}
    if len(gaps) != 1:
        raise ValueError(values)
    return gaps.pop()


def _and(items: list[str]) -> str:
    return " and ".join(filter(None, (", ".join(items[:-1]), items[-1])))


def next_run(expr: str, timezone: str, after: datetime) -> datetime | None:
    """The first time after `after` that matches the cron in its zone."""
    try:
        return next(iter(CronSim(expr, after.astimezone(zone(timezone)))))
    except StopIteration, CronSimError:
        return None


def longest_gap(expr: str, timezone: str, after: datetime) -> timedelta | None:
    """The longest wait between two of the cron's runs in the week after `after`, so a weekdays schedule counts its
    weekend, or between its next two runs when it runs less than weekly. None for a cron that never runs again."""
    try:
        times = CronSim(expr, after.astimezone(zone(timezone)))
        last = next(times)
        gap = None
        for t in times:
            gap = max(gap or t - last, t - last)
            if t > after + timedelta(days=8):
                break
            last = t
        return gap
    except StopIteration, CronSimError:
        return None


FREQUENCIES = {
    "minutes": "Every Few Minutes",
    "hourly": "Hourly",
    "daily": "Daily",
    "weekdays": "Weekdays",
    "weekends": "Weekends",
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

    if every in ("daily", "weekdays", "weekends", "weekly", "monthly"):
        try:
            at = time.fromisoformat(form.get("at", ""))
        except ValueError:
            raise ScheduleError("Enter a time, e.g. 06:00.") from None
        if every == "daily":
            return f"{at.minute} {at.hour} * * *"
        if every == "weekdays":
            return f"{at.minute} {at.hour} * * 1-5"
        if every == "weekends":
            return f"{at.minute} {at.hour} * * 0,6"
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


def form_for(cron: str, timezone: str) -> dict[str, Any]:
    """The frequency picker's choices for a stored schedule, so it can be edited the way it was made.

    Reads the cron back into the builder choices that write the same expression; anything the
    builder couldn't have written opens as a custom cron.
    """
    base: dict[str, Any] = {"timezone": timezone, "every": "cron", "cron": cron}
    for form in _candidates(cron):
        try:
            if _same(build_cron(form, form["days"]), cron):
                return {**base, **form}
        except ScheduleError:
            continue
    return base


def _same(built: str, cron: str) -> bool:
    """Whether two expressions match, allowing the day of week to be written differently (1-5 or 1,2,3,4,5)."""
    a, b = built.split(), cron.split()

    def days(field: str) -> set[str]:
        return {d for part in field.split(",") for d in _expand(part)} if field != "*" else {"*"}

    return a[:4] == b[:4] and days(a[4]) == days(b[4])


def _candidates(cron: str) -> list[dict[str, Any]]:
    fields = cron.split()
    if len(fields) != 5:
        return []
    minute, hour, dom, _, dow = fields
    every_day = [d for d, _ in WEEKDAYS]
    days = every_day if dow == "*" else [d for part in dow.split(",") for d in _expand(part)]
    found: list[dict[str, Any]] = []
    if minute.isdigit() and hour.isdigit():
        at = f"{int(hour):02d}:{int(minute):02d}"
        found += [
            {"every": every, "at": at, "day_of_month": dom if dom.isdigit() else "1", "days": days}
            for every in ("daily", "weekdays", "weekends", "monthly", "weekly")
        ]
    hours, _, step = hour.partition("/")
    start, _, end = hours.partition("-")
    span = (
        {"from_hour": "0", "to_hour": "23"} if hours == "*" else {"from_hour": start, "to_hour": end or start}
    )
    if minute.isdigit():
        found.append({"every": "hourly", "minute": minute, "hour_step": step or "1", "days": days, **span})
    if minute.startswith("*/") and not step:
        found.append({"every": "minutes", "minute_step": minute[2:], "days": days, **span})
    return found


def _expand(part: str) -> list[str]:
    """A day-of-week field's part as single days: 1-5 is Monday to Friday."""
    start, _, end = part.partition("-")
    if not (start.isdigit() and end.isdigit()):
        return [part]
    return [str(d % 7) for d in range(int(start), int(end) + 1)]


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
        return (
            f"{DAY_SETS[self.days]} {self.starts_at:%H:%M}–{self.ends_at:%H:%M} {zone_label(self.timezone)}"
        )


# Moving a schedule to MotherDuck, whose cron reads only UTC.


def _field_values(field: str, low: int, high: int) -> list[int]:
    """Every value a cron field matches: 9-17, */15, 1,3,5 and 8-18/2 as plain numbers."""
    found: set[int] = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        if span == "*":
            start, end = low, high
        elif "-" in span:
            a, _, b = span.partition("-")
            start, end = int(a), int(b)
        else:
            start = end = int(span)
            if step:
                end = high
        found.update(range(start, end + 1, int(step or 1)))
    return sorted(found)


def _field_text(values: list[int], low: int, high: int) -> str:
    """Numbers back as a cron field: * for all of them, a stepped range where they're evenly spaced, else runs."""
    if values == list(range(low, high + 1)):
        return "*"
    if len(values) > 2:
        step = values[1] - values[0]
        if step > 1 and all(b - a == step for a, b in pairwise(values)):
            return f"{values[0]}-{values[-1]}/{step}"
    runs: list[list[int]] = []
    for v in values:
        if runs and v == runs[-1][-1] + 1:
            runs[-1].append(v)
        else:
            runs.append([v])
    return ",".join(f"{r[0]}-{r[-1]}" if len(r) > 2 else ",".join(map(str, r)) for r in runs)


def _place(timezone: str) -> str:
    """A zone as a place people name: New York for America/New_York."""
    return zone_label(timezone).rsplit("/", 1)[-1]


def _offset_now(timezone: str, now: datetime) -> int:
    """The zone's offset from UTC at that moment, in minutes."""
    return int((now.astimezone(zone(timezone)).utcoffset() or timedelta()).total_seconds()) // 60


def to_utc(cron: str, timezone: str, now: datetime | None = None) -> tuple[str, str | None]:
    """The same schedule written for UTC, at the zone's offset now, and a note when that offset changes in the year.

    Raises ScheduleError when UTC can't say it exactly, rather than moving it to times it wouldn't have run.
    """
    cron = validate_cron(cron)
    now = now or datetime.now(UTC)
    zone(timezone)
    if timezone == "UTC":
        return cron, None
    offset = _offset_now(timezone, now)
    utc, shifted = _shifted(cron, -offset, timezone, "UTC", "set it in UTC")
    return utc, _season_note(timezone, now, offset) if shifted else None


def from_utc(cron: str, timezone: str, now: datetime | None = None) -> tuple[str, str | None]:
    """A UTC schedule written for a zone, at its offset now, and a note when that offset changes in the year: the way
    back from MotherDuck's cron to Duckbuild's clock, which keeps the zone's times through daylight saving.

    Raises ScheduleError when the zone can't say it exactly.
    """
    cron = validate_cron(cron)
    now = now or datetime.now(UTC)
    zone(timezone)
    if timezone == "UTC":
        return cron, None
    offset = _offset_now(timezone, now)
    local, shifted = _shifted(cron, offset, timezone, _place(timezone), "keep it in UTC")
    return local, _season_note(timezone, now, offset, back=True) if shifted else None


def _shifted(cron: str, shift: int, timezone: str, to: str, keep: str) -> tuple[str, bool]:
    """A valid cron moved by `shift` minutes, into the clock named `to`, and whether that changed when it runs:
    every so many minutes all day, all week, is the same in any zone. `keep` says how to leave it as it is."""
    minute, hour, dom, month, dow = cron.split()
    cannot = f"This schedule can't be moved to {to} exactly: "
    at_midnight = "midnight UTC" if to == "UTC" else f"midnight in {to}"

    # Minutes first, carrying into the hour.
    minutes = None
    hour_shift = shift // 60
    every_hour = hour == "*" and dom == "*" and month == "*" and dow == "*"
    if every_hour and {(m + shift) % 60 for m in _field_values(minute, 0, 59)} == set(
        _field_values(minute, 0, 59)
    ):
        return cron, False
    if shift % 60:
        if not minute.replace(",", "").isdigit():
            raise ScheduleError(
                cannot
                + f"{_place(timezone)} is a half hour off UTC, so its times would fall in different hours."
                f" Give it a fixed minute, or {keep}."
            )
        moved = [m + shift % 60 for m in _field_values(minute, 0, 59)]
        if len({m // 60 for m in moved}) > 1:
            raise ScheduleError(
                cannot + f"its minutes would fall in different hours in {to}. Give it one minute, or {keep}."
            )
        hour_shift += moved[0] // 60
        minutes = ",".join(str(m % 60) for m in sorted(moved, key=lambda m: m % 60))

    hours = [h + hour_shift for h in _field_values(hour, 0, 23)]
    days = {h // 24 for h in hours}
    every_day = dom == "*" and dow == "*" and month == "*"
    if len(days) > 1 and not every_day:
        raise ScheduleError(
            cannot
            + f"its hours cross midnight in {to} partway through, so its days would differ by the hour."
            f" Split it into two schedules at {at_midnight}, or {keep}."
        )
    day_shift = days.pop() if len(days) == 1 else 0
    new_hour = _field_text(sorted({h % 24 for h in hours}), 0, 23)
    new_dom, new_dow = dom, dow
    if day_shift:
        if month != "*":
            raise ScheduleError(
                cannot + "it runs in chosen months, and its days would move across a month's end."
            )
        if dom != "*":
            moved_days = [d + day_shift for d in _field_values(dom, 1, 31)]
            if any(not 1 <= d <= 28 for d in [*moved_days, *_field_values(dom, 1, 31)]):
                raise ScheduleError(
                    cannot + "its day of the month would move to a day not every month has."
                    f" Choose a day from {1 if day_shift > 0 else 2} to {27 if day_shift > 0 else 28}, or {keep}."
                )
            new_dom = _field_text(moved_days, 1, 31)
        if dow != "*":
            new_dow = _field_text(sorted({(d + day_shift) % 7 for d in _field_values(dow, 0, 7)}), 0, 6)
    return validate_cron(f"{minutes or minute} {new_hour} {new_dom} {month} {new_dow}"), True


def _season_note(timezone: str, now: datetime, offset: int, back: bool = False) -> str | None:
    """What daylight saving does to a schedule fixed at the zone's offset now, if the zone has it: by the zone's clocks
    for one moved to MotherDuck, or against MotherDuck's UTC times for one moved back to Duckbuild's clock."""
    place = zone(timezone)
    offsets = {
        int((now.replace(month=m, day=15).astimezone(place).utcoffset() or timedelta()).total_seconds()) // 60
        for m in (1, 7)
    }
    other = next((o for o in offsets if o != offset), None)
    if other is None:
        return None
    gap = abs(other - offset)
    amount = "an hour" if gap == 60 else "half an hour" if gap == 30 else f"{gap} minutes"
    direction = "later" if other > offset else "earlier"
    converted = (
        f"Converted at {_place(timezone)}'s offset now, UTC{_offset_label(timedelta(minutes=offset))}."
    )
    if back:
        return (
            f"{converted} Duckbuild follows daylight saving, so for part of the year it runs"
            f" {amount} {'earlier' if other > offset else 'later'} in UTC than MotherDuck ran it."
        )
    return (
        f"{converted} MotherDuck doesn't follow daylight saving, so for part of the year it runs {amount} {direction}"
        f" by {_place(timezone)}'s clocks."
    )
