"""Flights that Duckbuild's scheduler started get jobs, and jobs that deploy flights get a step that runs them."""

from importlib import resources

from psycopg.rows import dict_row

from duckbuild.db import Conn


def before(postgresql):
    """A database as it was before, with a project and a connection, and the migration to run on it."""
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    conn = Conn.connect(url, autocommit=True, row_factory=dict_row)
    for f in files:
        if f.name < "0096":
            conn.execute(f.read_bytes())
    conn.execute("insert into projects (slug, name, repo_url) values ('main', 'Main', 'r')")
    conn.execute("insert into connections (name, username) values ('c', 'sa')")
    return conn, next(f for f in files if f.name.startswith("0096")).read_bytes()


def test_flight_schedules_become_jobs(postgresql):
    conn, migration = before(postgresql)
    with conn:
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, raw_database, source_name)"
            " values (1, 1, 'prod', 'Production', 'deployed', 'release', 'raw', 'raw')"
        )
        conn.execute(
            """insert into jobs (environment_id, name, steps) values
               (1, 'Release Job', '[{"kind": "deploy_flights"}, {"kind": "dbt", "command": "build"}]'),
               (1, 'Run orders', '[{"kind": "dbt", "command": "build"}]')"""
        )
        conn.execute(
            "insert into flights (environment_id, name, path) values (1, 'orders', 'f/orders'), (1, 'events', 'f/events')"
        )
        conn.execute(
            "insert into flight_schedules (flight_id, cron, timezone, enabled, next_run_at, in_motherduck) values"
            " (1, '0 6 * * 1-5', 'Europe/Paris', true, now(), false),"
            " (1, '0 9 * * 0,6', 'Europe/Paris', false, null, false),"
            " (1, '0 12 * * *', 'UTC', true, null, true),"
            " (2, '30 * * * *', 'UTC', true, null, true)"
        )
        conn.execute(
            "insert into flight_blackouts (flight_id, timezone, days, starts_at, ends_at)"
            " values (1, 'Europe/Paris', 'every_day', '22:00', '04:00')"
        )
        conn.execute(
            "insert into runs (environment_id, project_id, trigger, kind) values (1, 1, 'git', 'job')"
        )
        conn.execute(
            "insert into flight_runs (flight_id, run_number, status, trigger, deploy_run_id)"
            " values (1, 1, 'succeeded', 'deploy', 1)"
        )
        with conn.transaction():
            conn.execute(migration)

        jobs = conn.execute("select name, steps from jobs order by id").fetchall()
        assert jobs[0]["steps"] == [
            {"kind": "deploy_flights"},
            {"kind": "run_flights", "which": "changed"},
            {"kind": "dbt", "command": "build"},
        ]
        # Only the flight Duckbuild started needs a job, named apart from the one that had its name.
        assert jobs[2:] == [
            {
                "name": "Run orders (Flight)",
                "steps": [{"kind": "run_flights", "which": "chosen", "flights": ["orders"]}],
            }
        ]
        assert conn.execute(
            "select cron, timezone, enabled, next_run_at is not null as due from job_schedules where job_id = 3 order by id"
        ).fetchall() == [
            {"cron": "0 6 * * 1-5", "timezone": "Europe/Paris", "enabled": True, "due": True},
            {"cron": "0 9 * * 0,6", "timezone": "Europe/Paris", "enabled": False, "due": False},
        ]
        assert conn.execute("select job_id, days::text as days from job_blackouts").fetchall() == [
            {"job_id": 3, "days": "every_day"}
        ]
        assert conn.execute("select flight_id, cron from flight_schedules order by id").fetchall() == [
            {"flight_id": 1, "cron": "0 12 * * *"},
            {"flight_id": 2, "cron": "30 * * * *"},
        ]
        assert conn.execute("select trigger, job_run_id from flight_runs").fetchone() == {
            "trigger": "job",
            "job_run_id": 1,
        }
        assert conn.execute("select * from run_flight_runs").fetchall() == [{"run_id": 1, "flight_run_id": 1}]


def test_a_pull_requests_flights_still_run(postgresql):
    conn, migration = before(postgresql)
    with conn:
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, raw_database, source_name,"
            " flight_database_key) select 1, 1, s, s, 'deployed', 'release', s, s, k from"
            " (values ('with_ci', 'TARGET_DATABASE'), ('without_ci', 'TARGET_DATABASE'), ('no_key', null)) v (s, k)"
        )
        conn.execute(
            """insert into jobs (environment_id, name, steps, on_pull_request, on_merges_and_releases) values
               (1, 'CI', '[{"kind": "dbt", "command": "build"}]', true, false),
               (2, 'Release', '[{"kind": "deploy_flights"}]', false, true),
               (3, 'Release', '[{"kind": "deploy_flights"}]', false, true)"""
        )
        with conn.transaction():
            conn.execute(migration)
        changed = {"kind": "run_flights", "which": "changed"}
        assert conn.execute(
            "select environment_id, name, steps from jobs where on_pull_request order by environment_id"
        ).fetchall() == [
            {"environment_id": 1, "name": "CI", "steps": [changed, {"kind": "dbt", "command": "build"}]},
            {"environment_id": 2, "name": "CI Job", "steps": [changed]},
        ]
