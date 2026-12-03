import re
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from duckbuild import schedules
from duckbuild.scheduler import Scheduler
from duckbuild.schedules import Blackout, ScheduleError
from tests.test_runs_web import make_viewer
from tests.test_worker import make_env, make_job

NY = ZoneInfo("America/New_York")


# Schedule arithmetic


def test_weekday_and_weekend_schedules():
    friday_night = datetime(2026, 11, 13, 23, 0, tzinfo=UTC)
    assert schedules.next_run("0 6 * * 1-5", "UTC", friday_night) == datetime(2026, 11, 16, 6, tzinfo=UTC)
    assert schedules.next_run("0 6 * * 6,0", "UTC", friday_night) == datetime(2026, 11, 14, 6, tzinfo=UTC)


@pytest.mark.parametrize(
    ("cron", "words"),
    [
        ("20 5-20/4 * * 1,2,3,4,5", "Weekdays at 05:20, 09:20, 13:20 and 17:20"),
        ("20 5 * * 0,6", "Weekends at 05:20"),
        ("0 6 * * *", "Daily at 06:00"),
        ("0 6 * * 1,3", "Mon and Wed at 06:00"),
        ("0 6 * * 5-7", "Fri, Sat and Sun at 06:00"),
        ("0 6 1 * *", "Monthly on day 1 at 06:00"),
        ("5 * * * *", "Every hour at :05"),
        ("0 8-18 * * 1-5", "Weekdays every hour, 08:00–18:00"),
        ("*/15 * * * *", "Every 15 minutes"),
        ("*/15 8-17 * * 1-5", "Weekdays every 15 minutes, 08:00–17:45"),
        # No short form, so the cron library's words.
        ("0 6 * 1 *", "At 06:00 every day in January"),
        ("not a cron", "not a cron"),
    ],
)
def test_schedules_in_words(cron, words):
    assert schedules.describe(cron) == words


def test_schedules_in_words_as_times_to_be_done_by():
    assert schedules.describe("20 5 * * 0,6", "by") == "Weekends by 05:20"
    assert schedules.describe("0 6 * 1 *", "by") == "By 06:00 every day in January"


def test_schedule_builder():
    every_day = [d for d, _ in schedules.WEEKDAYS]
    build = schedules.build_cron
    assert build({"every": "daily", "at": "06:30"}, []) == "30 6 * * *"
    assert build({"every": "weekdays", "at": "07:00"}, []) == "0 7 * * 1-5"
    assert build({"every": "weekends", "at": "09:30"}, []) == "30 9 * * 0,6"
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


def test_editing_reads_a_schedule_back_into_the_builder():
    every_day = [d for d, _ in schedules.WEEKDAYS]
    cases = {
        "30 6 * * *": {"every": "daily", "at": "06:30"},
        "0 7 * * 1-5": {"every": "weekdays", "at": "07:00"},
        "30 9 * * 0,6": {"every": "weekends", "at": "09:30"},
        "30 9 * * 6,0": {"every": "weekends", "at": "09:30"},
        "15 9 * * 1,6,0": {"every": "weekly", "at": "09:15", "days": ["1", "6", "0"]},
        "0 2 14 * *": {"every": "monthly", "at": "02:00", "day_of_month": "14"},
        "5 * * * *": {"every": "hourly", "minute": "5", "hour_step": "1", "days": every_day},
        "0 6-18/2 * * 1,2,3,4,5": {"every": "hourly", "hour_step": "2", "from_hour": "6", "to_hour": "18"},
        # Written before the builder kept days as a list; the same times, so it opens in the builder.
        "0 * * * 1-5": {"every": "hourly", "days": ["1", "2", "3", "4", "5"]},
        "*/15 8-17 * * *": {"every": "minutes", "minute_step": "15", "from_hour": "8", "to_hour": "17"},
        # Nothing the builder writes: open as cron.
        "0 6 1,15 * *": {"every": "cron", "cron": "0 6 1,15 * *"},
        "0 6 * 1 *": {"every": "cron"},
    }
    for cron, expected in cases.items():
        form = schedules.form_for(cron, "Europe/Paris")
        assert form["timezone"] == "Europe/Paris"
        assert {k: form.get(k) for k in expected} == expected, cron


def test_time_zone_and_daylight_saving():
    # 06:00 in New York is 11:00 UTC in winter and 10:00 UTC in summer.
    winter = schedules.next_run("0 6 * * *", "America/New_York", datetime(2026, 1, 10, tzinfo=UTC))
    summer = schedules.next_run("0 6 * * *", "America/New_York", datetime(2026, 7, 10, tzinfo=UTC))
    assert winter and summer
    assert winter.astimezone(UTC).hour == 11 and summer.astimezone(UTC).hour == 10


def test_timezones_run_west_to_east():
    winter = schedules.timezones(datetime(2026, 1, 10, tzinfo=UTC))
    names = [z.name for z in winter]
    assert names.index("Pacific/Honolulu") < names.index("America/New_York") < names.index("UTC")
    assert names.index("UTC") < names.index("Asia/Kolkata") < names.index("Pacific/Auckland")
    labels = {z.name: (z.label, z.offset) for z in winter}
    assert labels["America/New_York"] == ("America/New York", "−5")
    assert labels["Asia/Kolkata"] == ("Asia/Kolkata", "+5:30")
    assert labels["UTC"] == ("UTC", "+0")
    # Each place's zone, not the aliases and POSIX-style names that only crowd the list.
    assert "Asia/Kolkata" in names and not {"Asia/Calcutta", "US/Eastern", "EST5EDT", "Etc/GMT+5"} & set(
        names
    )
    # Daylight saving moves a zone: New York is an hour further east in summer.
    summer = {z.name: z for z in schedules.timezones(datetime(2026, 7, 10, tzinfo=UTC))}
    assert summer["America/New_York"].offset == "−4"


def test_timezones_carry_their_abbreviations():
    winter = {z.name: z for z in schedules.timezones(datetime(2026, 1, 10, tzinfo=UTC))}
    summer = {z.name: z for z in schedules.timezones(datetime(2026, 7, 10, tzinfo=UTC))}
    assert (
        winter["America/New_York"].abbreviation == "EST" and summer["America/New_York"].abbreviation == "EDT"
    )
    # Both of the year's, so EST still finds New York in July.
    assert {"EST", "EDT"} <= set(summer["America/New_York"].abbreviations)
    assert winter["Asia/Kolkata"].abbreviation == "IST"
    # A zone tzdata names only by its offset (+04) has no abbreviation to show.
    assert winter["Asia/Dubai"].abbreviation == "" and winter["Asia/Dubai"].abbreviations == ()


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


def test_paused_job_schedules_dont_fire(scheduler, clock, sql, keys):
    job = make_job(sql, make_env(sql, keys), schedules_paused=True)
    add_schedule(sql, job, next_run_at=clock.value)
    unset = add_schedule(sql, job)
    assert scheduler.tick(sql) == 0
    assert triggers(sql) == []
    row = sql.execute("select next_run_at from job_schedules where id = %s", (unset,)).fetchone()
    assert row["next_run_at"] is None


# The job page


def test_schedule_management(app, admin, sql):
    browser, _ = admin
    browser.post(
        "/projects/main/environments",
        data={
            "name": "Production",
            "slug": "prod",
            "ref_kind": "branch",
            "ref_name": "main",
            "connection_id": "1",
            "target_database": "analytics_prod",
            "dbt_target": "prod",
        },
    )
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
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
    assert "Weekdays at 06:00" in page and "(America/New York)" in page and 'action="/schedules/' not in page
    # The next run is a moment the browser shows as a relative date; without script it reads in UTC.
    assert re.search(r'Next run <time datetime="[^"]+">[^<]+ UTC</time>', page)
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
    assert "Every Day 22:00–02:00 UTC" in browser.get(f"/jobs/{job}").text
    assert "No recipients for this job alone." in browser.get(f"/jobs/{job}/edit/alerts").text

    # The job page links each editable fact straight to its tab, for those who can edit it.
    page = browser.get(f"/jobs/{job}").text
    assert f'class="fact-edit" href="/jobs/{job}/edit/schedule"' in page
    assert f'class="fact-edit" href="/jobs/{job}/edit/alerts"' in page

    viewer = make_viewer(app, browser)
    assert viewer.get(f"/jobs/{job}").status_code == 403
    assert viewer.get(f"/jobs/{job}/edit/schedule").status_code == 403
    assert (
        viewer.post(
            f"/jobs/{job}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"}
        ).status_code
        == 403
    )


def make_scheduled_job(browser, sql):
    browser.post(
        "/projects/main/environments",
        data={
            "name": "Production",
            "slug": "prod",
            "ref_kind": "branch",
            "ref_name": "main",
            "connection_id": "1",
            "target_database": "analytics_prod",
            "dbt_target": "prod",
        },
    )
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    browser.post(f"/jobs/{job}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"})
    return job, sql.execute("select id from job_schedules").fetchone()["id"]


def test_edit_a_schedule(app, admin, sql):
    browser, _ = admin
    job, schedule = make_scheduled_job(browser, sql)

    page = browser.get(f"/jobs/{job}/edit/schedule?edit={schedule}").text
    assert "Edit Schedule" in page and f'action="/schedules/{schedule}"' in page
    assert 'value="06:00"' in page and '<option value="daily" selected>' in page

    bad = browser.post(
        f"/schedules/{schedule}", data={"every": "cron", "cron": "0 25 * * *", "timezone": "UTC"}
    )
    assert bad.status_code == 422 and "Bad hour" in bad.text and "Edit Schedule" in bad.text

    browser.post(
        f"/schedules/{schedule}",
        data={"every": "weekly", "at": "07:30", "days": ["1", "3"], "timezone": "America/New_York"},
    )
    row = sql.execute("select cron, timezone, next_run_at from job_schedules").fetchone()
    assert (row["cron"], row["timezone"]) == ("30 7 * * 1,3", "America/New_York")
    assert row["next_run_at"].astimezone(NY).strftime("%H:%M %a") in ("07:30 Mon", "07:30 Wed")
    assert sql.execute("select count(*) as n from job_schedules").fetchone()["n"] == 1

    # A paused schedule stays paused with its new times.
    browser.post(f"/schedules/{schedule}/toggle")
    browser.post(f"/schedules/{schedule}", data={"every": "daily", "at": "05:00", "timezone": "UTC"})
    row = sql.execute("select cron, enabled, next_run_at from job_schedules").fetchone()
    assert row == {"cron": "0 5 * * *", "enabled": False, "next_run_at": None}

    # Another job's schedule can't be opened under this one.
    assert browser.get(f"/jobs/{job + 1}/edit/schedule?edit={schedule}").status_code == 404


def test_pause_all_of_a_jobs_schedules(app, admin, sql):
    browser, _ = admin
    job, first = make_scheduled_job(browser, sql)
    browser.post(
        f"/jobs/{job}/schedules",
        data={
            "every": "hourly",
            "hour_step": "1",
            "minute": "0",
            "days": [d for d, _ in schedules.WEEKDAYS],
            "timezone": "UTC",
        },
    )
    browser.post(f"/schedules/{first}/toggle")  # paused on its own

    browser.post(f"/jobs/{job}/schedules/toggle")
    assert sql.execute("select schedules_paused from jobs").fetchone()["schedules_paused"] is True
    rows = sql.execute("select enabled, next_run_at from job_schedules order by id").fetchall()
    assert rows == [{"enabled": False, "next_run_at": None}, {"enabled": True, "next_run_at": None}]
    assert "Resume Schedules" in browser.get(f"/jobs/{job}/edit/schedule").text
    assert "All paused" in browser.get(f"/jobs/{job}").text
    assert "Paused" in browser.get("/jobs").text

    # Resuming one schedule or editing one while the job is paused doesn't start it.
    browser.post(f"/schedules/{first}/toggle")
    browser.post(f"/schedules/{first}", data={"every": "daily", "at": "05:00", "timezone": "UTC"})
    assert (
        sql.execute("select next_run_at from job_schedules where id = %s", (first,)).fetchone()["next_run_at"]
        is None
    )

    browser.post(f"/jobs/{job}/schedules/toggle")
    assert sql.execute("select schedules_paused from jobs").fetchone()["schedules_paused"] is False
    assert all(r["next_run_at"] for r in sql.execute("select next_run_at from job_schedules"))
    actions = [r["action"] for r in sql.execute("select action from audit_log order by id")]
    assert "schedules.pause" in actions and "schedules.resume" in actions and "schedule.update" in actions


def test_a_stored_alias_stays_chosen(app, admin, sql):
    browser, _ = admin
    job, schedule = make_scheduled_job(browser, sql)
    sql.execute("update job_schedules set timezone = 'US/Eastern' where id = %s", (schedule,))
    page = browser.get(f"/jobs/{job}/edit/schedule?edit={schedule}").text
    assert '<option value="US/Eastern" selected>US/Eastern</option>' in page
    assert 'data-text="America/New York" data-short="E' in page


# Moving a schedule to MotherDuck's UTC cron

WINTER = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def test_to_utc_moves_times_and_days():
    note = schedules.to_utc("0 6 * * *", "America/New_York", WINTER)[1]
    assert schedules.to_utc("0 6 * * *", "America/New_York", WINTER)[0] == "0 11 * * *"
    assert note and "UTC−5" in note and "an hour later by New York's clocks" in note
    # Past midnight, weekdays move a day with it.
    assert schedules.to_utc("0 20 * * 1-5", "America/New_York", WINTER)[0] == "0 1 * * 2-6"
    assert schedules.to_utc("*/15 9-17 * * 1-5", "America/New_York", WINTER)[0] == "*/15 14-22 * * 1-5"
    assert schedules.to_utc("0 20 1 * *", "America/New_York", WINTER)[0] == "0 1 2 * *"
    # Every day, hours may wrap past midnight unevenly.
    assert schedules.to_utc("0 18-23 * * *", "America/New_York", WINTER)[0] == "0 0-4,23 * * *"
    # A half-hour zone moves the minutes, and has no daylight saving to note.
    assert schedules.to_utc("30 9 * * *", "Asia/Kolkata", WINTER) == ("0 4 * * *", None)
    assert schedules.to_utc("*/15 * * * *", "Asia/Kolkata", WINTER) == ("*/15 * * * *", None)
    # In summer New York is an hour nearer UTC, and the note says the other way.
    summer = schedules.to_utc("0 6 * * *", "America/New_York", datetime(2026, 7, 1, tzinfo=UTC))
    assert summer[0] == "0 10 * * *" and "an hour earlier" in (summer[1] or "")
    assert schedules.to_utc("0 6 * * 1", "UTC", WINTER) == ("0 6 * * 1", None)


@pytest.mark.parametrize(
    ("cron", "timezone", "why"),
    [
        ("0 20 31 * *", "America/New_York", "a day not every month has"),
        ("0 18-23 * * 1-5", "America/New_York", "cross midnight in UTC partway through"),
        ("*/15 9-17 * * *", "Asia/Kolkata", "a half hour off UTC"),
        ("0 0 * 1 *", "Europe/Berlin", "chosen months"),
    ],
)
def test_to_utc_refuses_what_utc_cant_say(cron, timezone, why):
    with pytest.raises(schedules.ScheduleError, match=why):
        schedules.to_utc(cron, timezone, WINTER)
