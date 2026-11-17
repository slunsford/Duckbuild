from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from duck_wrangler import schedules
from duck_wrangler.scheduler import Scheduler
from duck_wrangler.schedules import Blackout, ScheduleError
from tests.test_runs_web import make_viewer
from tests.test_worker import make_env, make_job

NY = ZoneInfo("America/New_York")


# Schedule arithmetic


def test_weekday_and_weekend_schedules():
    friday_night = datetime(2026, 11, 13, 23, 0, tzinfo=UTC)
    assert schedules.next_run("0 6 * * 1-5", "UTC", friday_night) == datetime(2026, 11, 16, 6, tzinfo=UTC)
    assert schedules.next_run("0 6 * * 6,0", "UTC", friday_night) == datetime(2026, 11, 14, 6, tzinfo=UTC)


def test_schedule_builder():
    every_day = [d for d, _ in schedules.WEEKDAYS]
    build = schedules.build_cron
    assert build({"every": "daily", "at": "06:30"}, []) == "30 6 * * *"
    assert build({"every": "weekdays", "at": "07:00"}, []) == "0 7 * * 1-5"
    assert build({"every": "weekly", "at": "09:15"}, ["0", "1", "6"]) == "15 9 * * 1,6,0"
    assert build({"every": "monthly", "at": "02:00", "day_of_month": "1"}, []) == "0 2 1 * *"
    assert build({"every": "hourly", "hour_step": "1", "minute": "5"}, every_day) == "5 * * * *"
    assert (
        build(
            {"every": "hourly", "hour_step": "2", "minute": "0", "from_hour": "6", "to_hour": "18"},
            ["1", "2", "3", "4", "5"],
        )
        == "0 6-18/2 * * 1,2,3,4,5"
    )
    assert build({"every": "minutes", "minute_step": "15"}, every_day) == "*/15 * * * *"
    assert build({"every": "cron", "cron": " 0  6 * * 1-5 "}, []) == "0 6 * * 1-5"
    for form, days, message in [
        ({"every": "weekly", "at": "06:00"}, [], "at least one day"),
        ({"every": "daily", "at": ""}, [], "Enter a time"),
        ({"every": "hourly", "hour_step": "5"}, every_day, "hours apart"),
        (
            {"every": "hourly", "hour_step": "1", "from_hour": "20", "to_hour": "4"},
            every_day,
            "past midnight",
        ),
        ({"every": "monthly", "at": "06:00", "day_of_month": "31"}, [], "1 to 28"),
        ({"every": "cron", "cron": "0 25 * * *"}, [], "Bad hour"),
    ]:
        with pytest.raises(schedules.ScheduleError, match=message):
            build(form, days)


def test_time_zone_and_daylight_saving():
    # 06:00 in New York is 11:00 UTC in winter and 10:00 UTC in summer.
    winter = schedules.next_run("0 6 * * *", "America/New_York", datetime(2026, 1, 10, tzinfo=UTC))
    summer = schedules.next_run("0 6 * * *", "America/New_York", datetime(2026, 7, 10, tzinfo=UTC))
    assert winter and summer
    assert winter.astimezone(UTC).hour == 11 and summer.astimezone(UTC).hour == 10


def test_cron_validation():
    assert schedules.validate_cron("  0  6 * * 1-5 ") == "0 6 * * 1-5"
    for bad in ("61 * * * *", "* * * *", "@daily"):
        with pytest.raises(ScheduleError):
            schedules.validate_cron(bad)
    with pytest.raises(ScheduleError):
        schedules.zone("Mars/Olympus")


def test_blackout_windows():
    same_day = Blackout("America/New_York", "weekdays", time(9), time(17))
    assert same_day.covers(datetime(2026, 11, 16, 12, tzinfo=NY))  # Monday noon
    assert not same_day.covers(datetime(2026, 11, 14, 12, tzinfo=NY))  # Saturday noon
    assert not same_day.covers(datetime(2026, 11, 16, 17, tzinfo=NY))  # the end is exclusive

    overnight = Blackout("UTC", "weekdays", time(22), time(2))
    assert overnight.covers(datetime(2026, 11, 13, 23, tzinfo=UTC))  # Friday 23:00
    assert overnight.covers(datetime(2026, 11, 14, 1, tzinfo=UTC))  # early Saturday, Friday's window
    assert not overnight.covers(datetime(2026, 11, 16, 1, tzinfo=UTC))  # early Monday, Sunday's window


# The scheduler


class Clock:
    def __init__(self, now: datetime):
        self.value = now

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def clock():
    return Clock(datetime(2026, 11, 16, 12, 0, tzinfo=UTC))  # a Monday


@pytest.fixture
def scheduler(settings, clock):
    return Scheduler(settings, now=clock)


def add_schedule(sql, job_id, cron="0 * * * *", next_run_at=None, timezone="UTC"):
    return sql.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, %s, %s) returning id",
        (job_id, cron, timezone, next_run_at),
    ).fetchone()["id"]


def triggers(sql):
    return sql.execute("select outcome, reason, run_id, due_at from trigger_log order by id").fetchall()


def test_due_schedule_queues_a_run(scheduler, clock, sql, keys):
    job = make_job(sql, make_env(sql, keys))
    schedule = add_schedule(sql, job, next_run_at=clock.value)
    assert scheduler.tick(sql) == 1

    [t] = triggers(sql)
    assert t["outcome"] == "queued" and t["reason"] is None
    run = sql.execute("select id, trigger from runs").fetchone()
    assert t["run_id"] == run["id"] and run["trigger"] == "schedule"
    row = sql.execute("select next_run_at from job_schedules where id = %s", (schedule,)).fetchone()
    assert row["next_run_at"] == clock.value + timedelta(hours=1)
    # Nothing is due again until then.
    assert scheduler.tick(sql) == 0


def test_new_schedules_get_a_next_time(scheduler, clock, sql, keys):
    schedule = add_schedule(sql, make_job(sql, make_env(sql, keys)), cron="30 * * * *")
    scheduler.tick(sql)
    row = sql.execute("select next_run_at from job_schedules where id = %s", (schedule,)).fetchone()
    assert row["next_run_at"] == clock.value + timedelta(minutes=30)


def test_missed_runs_fire_once_after_downtime(scheduler, clock, sql, keys):
    job = make_job(sql, make_env(sql, keys))
    add_schedule(sql, job, next_run_at=clock.value - timedelta(hours=3))
    scheduler.tick(sql)
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 1
    [t] = triggers(sql)
    assert t["outcome"] == "queued" and "started late, running once for 3 missed times" in t["reason"]
    assert sql.execute("select next_run_at from job_schedules").fetchone()[
        "next_run_at"
    ] == clock.value + timedelta(hours=1)


def test_skips_while_previous_run_is_active(scheduler, clock, sql, keys):
    job = make_job(sql, make_env(sql, keys))
    add_schedule(sql, job, next_run_at=clock.value)
    scheduler.tick(sql)
    clock.value += timedelta(hours=1)
    scheduler.tick(sql)
    first, second = triggers(sql)
    assert second["outcome"] == "skipped"
    assert second["reason"] == f"The previous run, #{first['run_id']}, is still queued."


def test_skips_in_blackout_and_when_disabled(scheduler, clock, sql, keys):
    env = make_env(sql, keys)
    blacked_out = make_job(sql, env, name="Blacked out")
    disabled = make_job(sql, env, name="Disabled", enabled=False)
    sql.execute(
        "insert into job_blackouts (job_id, timezone, days, starts_at, ends_at) values (%s, 'UTC', 'weekdays', '11:00', '13:00')",
        (blacked_out,),
    )
    add_schedule(sql, blacked_out, next_run_at=clock.value)
    add_schedule(sql, disabled, next_run_at=clock.value)
    scheduler.tick(sql)
    reasons = sorted(t["reason"] for t in triggers(sql))
    assert reasons == ["Inside the blackout window Weekdays 11:00–13:00 UTC.", "The job is disabled."]
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0


# The job page


def test_schedule_management(app, admin, sql):
    browser, _ = admin
    browser.post(
        "/environments",
        data={
            "name": "Production",
            "slug": "prod",
            "ref_kind": "branch",
            "ref_name": "main",
            "service_account": "sa",
            "target_database": "analytics_prod",
            "dbt_target": "prod",
        },
    )
    browser.post("/environments/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]

    bad = browser.post(
        f"/jobs/{job}/schedules", data={"every": "cron", "cron": "0 25 * * *", "timezone": "UTC"}
    )
    assert bad.status_code == 422 and "Bad hour" in bad.text
    bad_zone = browser.post(
        f"/jobs/{job}/schedules", data={"every": "daily", "at": "06:00", "timezone": "Nowhere"}
    )
    assert "Unknown time zone" in bad_zone.text

    browser.post(
        f"/jobs/{job}/schedules",
        data={"every": "weekdays", "at": "06:00", "timezone": "America/New_York"},
    )
    assert sql.execute("select cron from job_schedules").fetchone()["cron"] == "0 6 * * 1-5"
    page = browser.get(f"/jobs/{job}").text
    # The job page only shows the schedule; editing it is on the Schedule tab.
    assert "At 06:00" in page and "EST" in page and 'action="/schedules/' not in page
    assert 'action="/schedules/' in browser.get(f"/jobs/{job}/edit/schedule").text

    schedule = sql.execute("select id, next_run_at from job_schedules").fetchone()
    assert schedule["next_run_at"].astimezone(NY).hour == 6
    browser.post(f"/schedules/{schedule['id']}/toggle")
    assert sql.execute("select enabled, next_run_at from job_schedules").fetchone() == {
        "enabled": False,
        "next_run_at": None,
    }

    browser.post(
        f"/jobs/{job}/blackouts",
        data={"starts_at": "22:00", "ends_at": "02:00", "timezone": "UTC", "days": "every_day"},
    )
    assert "Every day 22:00–02:00 UTC" in browser.get(f"/jobs/{job}").text
    assert "No recipients for this job alone." in browser.get(f"/jobs/{job}/edit/alerts").text

    viewer = make_viewer(app, browser)
    assert viewer.get(f"/jobs/{job}").status_code == 200
    assert viewer.get(f"/jobs/{job}/edit/schedule").status_code == 403
    assert (
        viewer.post(
            f"/jobs/{job}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"}
        ).status_code
        == 403
    )
