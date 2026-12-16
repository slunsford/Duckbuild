import contextlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from duckbuild import flights, gitevents, ingest, operations, runs, steps
from duckbuild.worker import flight_api
from duckbuild.worker import flights as flight_work
from duckbuild.worker.errors import RunError
from tests.conftest import git
from tests.test_ingest import FLIGHTS
from tests.test_worker import TOKEN, log_text, make_env, run_row, shipping_job

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


class FakeAccount:
    """A MotherDuck account's flights, behind the same methods as FlightAPI."""

    def __init__(self):
        self.flights: dict[str, str] = {}  # name -> flight id
        self.versions: dict[str, list[dict]] = {}
        self.run_data: dict[str, list[dict]] = {}
        self.log_data: dict[tuple[str, int], list[str]] = {}
        self.snapshots: list[tuple[str, str]] = []
        self.databases = {"ingest"}
        self.cancelled: list[tuple[str, int]] = []
        self.fail_create: str | None = None
        self.tokens: list[str] = []
        self.published: list[tuple] = []
        self.query_history: list[str] | None = None
        # How a run started through the API ends: at once, as this status, or (None) not until finish() is called.
        self.run_result: str | None = "SUCCEEDED"
        self.grants: dict[str, list[dict]] = {}
        self.named: dict[str, list[dict]] = {}  # database -> snapshots
        self.fail_snapshot: str | None = None
        self.deleted: list[str] = []
        self.dropped: list[str] = []
        self.clones: list[tuple[str, str]] = []
        self.crons: dict[str, tuple[str, str]] = {}  # flight id -> (cron, ACTIVE or DISABLED)
        self.cron_writes: list[tuple[str, str]] = []
        self.secrets: set[str] = set()  # lower-case, as MotherDuck lists them

    @contextlib.contextmanager
    def open(self, token, work_dir):
        self.tokens.append(token)
        yield self

    def secret_names(self) -> set[str]:
        return set(self.secrets)

    # FlightAPI

    def list_flights(self):
        return [
            {
                "flight_id": fid,
                "flight_name": name,
                "current_version": len(self.versions[fid]),
                "schedule_cron": self.crons.get(fid, (None, None))[0],
                "schedule_status": self.crons.get(fid, (None, None))[1],
            }
            for name, fid in self.flights.items()
        ]

    def version(self, flight_id, number):
        return self.versions[str(flight_id)][number - 1]

    def create(self, name, fields):
        if self.fail_create:
            raise RunError(self.fail_create)
        fid = str(uuid.uuid4())
        self.flights[name] = fid
        self.versions[fid] = [self._fields(fields, {})]
        self.run_data[fid] = []
        return {"flight_id": fid, "current_version": 1}

    def update(self, flight_id, fields):
        history = self.versions[str(flight_id)]
        history.append(self._fields(fields, history[-1]))
        return {"flight_id": flight_id, "current_version": len(history)}

    @staticmethod
    def _fields(fields, previous):
        version = dict(previous)
        for key, value in fields.items():
            if key == "chart":
                version["metadata"] = {"chart": value}
            else:
                version[key] = value
        return version

    def set_schedule(self, flight_id, cron):
        self.cron_writes.append((str(flight_id), cron))
        if cron:
            self.crons[str(flight_id)] = (cron, "ACTIVE")
        elif str(flight_id) in self.crons:
            del self.crons[str(flight_id)]
        else:
            raise RunError("The flight has no schedule to clear.")

    def database_exists(self, name):
        return name in self.databases

    def snapshot(self, database, name):
        if self.fail_snapshot:
            raise RunError(self.fail_snapshot)
        self.snapshots.append((database, name))
        self.named.setdefault(database, []).append({"snapshot_name": name, "created_ts": datetime.now(UTC)})

    def latest_snapshot_name(self, database):
        found = self.named.get(database) or []
        return found[-1]["snapshot_name"] if found else None

    def named_snapshots(self, database, prefix):
        return [dict(s) for s in self.named.get(database, []) if s["snapshot_name"].startswith(prefix)]

    def unname_snapshot(self, database, name):
        self.named[database] = [s for s in self.named[database] if s["snapshot_name"] != name]

    def clone(self, source, name):
        self.clones.append((source, name))
        self.databases.add(name)

    def create_database(self, name):
        self.databases.add(name)

    def drop_database(self, name):
        self.dropped.append(name)
        self.databases.discard(name)

    def delete(self, flight_id):
        self.deleted.append(str(flight_id))
        name = next(n for n, fid in self.flights.items() if fid == str(flight_id))
        del self.flights[name]

    def grantees(self, flight_id):
        return [dict(g) for g in self.grants.get(str(flight_id), [])]

    def grant(self, flight_id, grantee, revoke=False):
        kind, name = grantee
        rows = self.grants.setdefault(str(flight_id), [])
        row = {"grantee_name": name or "_ORG_1", "grantee_type": kind.upper(), "privilege": "RUN"}
        if revoke:
            rows[:] = [
                r
                for r in rows
                if (r["grantee_type"].lower(), r["grantee_name"]) != (kind, row["grantee_name"])
            ]
        else:
            rows.append(row)

    def runs(self, flight_id, limit=20, offset=0):
        return list(reversed(self.run_data[str(flight_id)]))[offset : offset + limit]

    def run(self, flight_id):
        name = next(n for n, fid in self.flights.items() if fid == str(flight_id))
        number = self.add_run(name, "PENDING", scheduled=False)
        found = dict(self.run_data[str(flight_id)][number - 1])
        if self.run_result == "INTERRUPTED":
            # Cut off, for example by its time limit: MotherDuck reports a failure with no exit code.
            self.finish(name, number, "FAILED", exit_code=None)
        elif self.run_result:
            self.finish(name, number, self.run_result, exit_code=0 if self.run_result == "SUCCEEDED" else 1)
        return found

    def logs(self, flight_id, number, limit):
        return self.log_data[(str(flight_id), number)][-limit:]

    def cancel(self, flight_id, number):
        self.cancelled.append((str(flight_id), number))

    def queries(self, flight_id, run_uuid):
        if self.query_history is None:
            raise RunError("Query History is not available on your plan.")
        return self.query_history

    def publish(self, database, share, update_mode):
        self.published.append((database, share, update_mode))
        return f"Took a snapshot of {database}"

    # Test helpers

    def add_run(self, name, status, exit_code=None, scheduled=True, lines=("hello",)):
        fid = self.flights[name]
        number = len(self.run_data[fid]) + 1
        started = NOW + timedelta(minutes=number)
        self.run_data[fid].append(
            {
                "run_id": uuid.uuid4(),
                "run_number": number,
                "status": f"RUN_STATUS_{status}",
                "exit_code": exit_code,
                "is_scheduled": scheduled,
                "flight_version": len(self.versions[fid]),
                "started_by_name": "ingest_sa",
                "created_at": started,
                "started_at": started,
                "ended_at": None if status in ("PENDING", "RUNNING") else started + timedelta(seconds=30),
                "cancelled_at": None,
            }
        )
        self.log_data[(fid, number)] = list(lines)
        return number

    def finish(self, name, number, status, exit_code=None, lines=("done",)):
        fid = self.flights[name]
        run = self.run_data[fid][number - 1]
        run.update(
            status=f"RUN_STATUS_{status}",
            exit_code=exit_code,
            ended_at=run["started_at"] + timedelta(seconds=30),
        )
        self.log_data[(fid, number)] = list(lines)


def write_flight(repo: Path, name: str, source="print('hi')\n", meta=None, requirements="duckdb==1.5.6\n"):
    directory = repo / "flights" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "main.py").write_text(source)
    (directory / "requirements.txt").write_text(requirements)
    # Unless a test says otherwise, a deploy doesn't run the flight, so run numbers stay the test's own.
    meta = meta if meta is not None else {"name": name, "run_on_deploy": False}
    (directory / "flight.metadata.json").write_text(json.dumps(meta))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"flight {name}")


def flights_env(sql, keys, slug="ingest", **overrides) -> int:
    values = {
        "target_database": None,
        "raw_database": "ingest",
        "source_name": "ingest",
        "dbt_target": None,
        "dbt_version": None,
        "flight_database_key": None,
        **overrides,
    }
    env_id = make_env(sql, keys, slug=slug, **values)
    env = sql.execute("select * from environments where id = %s", (env_id,)).fetchone()
    ingest.ensure_managed_share(sql, env)
    return env_id


def deploy(worker, sql, env_id) -> int:
    run_id, _ = operations.deploy_flights(sql, env_id, "manual", None)
    assert worker.run_once()
    return run_id


def ship(worker, sql, env_id, *more: str) -> int:
    """Deploy the environment's flights and run the ones that changed, then any more steps, in one run."""
    run_id = runs.enqueue(
        sql,
        environment_id=env_id,
        steps=[steps.record(s) for s in ("deploy flights", "run flights --changed", *more)],
        trigger="manual",
    )
    assert worker.run_once()
    return run_id


def follow(worker):
    worker.flights_checked.clear()
    flight_work.follow(worker)


# Reading the repository


def test_scan_reads_each_flight_directory(tmp_path):
    (tmp_path / "flights" / "orders").mkdir(parents=True)
    (tmp_path / "flights" / "orders" / "main.py").write_text("print(1)\n")
    (tmp_path / "flights" / "orders" / "chart.mmd").write_text("flowchart TD\n  a --> b\n")
    (tmp_path / "flights" / "orders" / "flight.metadata.json").write_text(
        json.dumps(
            {
                "id": "kept-by-the-cli",
                "name": "orders_sync",
                "config": {"REGION": "eu", "LIMIT": 5},
                "max_runtime_sec": 600,
                "instance_type": "F4",
                "schedule_cron": "0 * * * *",
                "colour": "blue",
            }
        )
    )
    (tmp_path / "flights" / "broken").mkdir()
    (tmp_path / "flights" / "broken" / "flight.metadata.json").write_text("{}")
    (tmp_path / "flights" / "notes").mkdir()  # No metadata: not a flight.

    found, problems = flights.scan(tmp_path, "flights")
    assert problems == ["flights/broken: There's no main.py."]
    [flight] = found
    assert (flight.name, flight.path, flight.requirements_txt) == ("orders_sync", "flights/orders", "")
    assert flight.config == {"REGION": "eu", "LIMIT": "5"}
    assert (flight.max_runtime_sec, flight.instance_type, flight.chart) == (
        600,
        "F4",
        "flowchart TD\n  a --> b",
    )
    assert flight.notes == [
        "Left its schedule alone: Duckbuild doesn't deploy schedules from the repository.",
        "Ignored colour in flight.metadata.json.",
    ]
    assert flights.scan(tmp_path, "../elsewhere") == (
        [],
        ["The flights directory ../elsewhere must be inside the repository."],
    )
    assert flights.scan(tmp_path, "missing") == ([], [])


def test_changes_send_only_what_differs():
    flight = flights.Flight(name="a", path="flights/a", source_code="print(1)\n", requirements_txt="duckdb\n")
    assert flights.changes(flight, None) == {"source_code": "print(1)\n", "requirements_txt": "duckdb\n"}
    deployed = {"source_code": "print(1)", "requirements_txt": "duckdb", "config": {"X": "1"}, "metadata": {}}
    # Trailing newlines don't count, and a field the metadata leaves out keeps MotherDuck's value.
    assert flights.changes(flight, deployed) == {}
    flight.config = {}
    flight.chart = "flowchart TD"
    assert flights.changes(flight, deployed) == {"chart": "flowchart TD", "config": {}}


def test_statuses_and_literals():
    assert flights.run_status("RUN_STATUS_SUCCEEDED", 0) == "succeeded"
    assert flights.run_status("FAILED", 1) == "failed"
    assert flights.run_status("RUN_STATUS_FAILED", None) == "interrupted"
    assert flights.run_status("RUN_STATUS_RUNNING", None) == "running"
    args = flight_api.arguments(
        {
            "name": "it's",
            "config": {"K": "v'1"},
            "flight_secret_names": [],
            "max_runtime_sec": 60,
            "chart": "",
        }
    )
    assert args == (
        "name := 'it''s', config := MAP {'K': 'v''1'}::MAP(VARCHAR, VARCHAR),"
        " flight_secret_names := []::VARCHAR[], max_runtime_sec := 60::UINTEGER,"
        " metadata := MAP {'chart': ''}::MAP(VARCHAR, VARCHAR)"
    )


# Deploying


def test_deploy_creates_updates_and_leaves_alone(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders", meta={"name": "orders", "schedule_cron": "0 * * * *"})

    first = deploy(worker, sql, env_id)
    assert run_row(sql, first)["status"] == "success", log_text(sql, first)
    log = log_text(sql, first)
    assert "Found 1 flight in flights/: orders" in log and "Created orders (version 1)" in log
    assert "Nothing runs orders yet: add it to a job, or add a schedule on its page." in log
    assert sql.execute("select remind_to_schedule from flights").fetchone()["remind_to_schedule"]
    assert "orders: Left its schedule alone" in log
    assert TOKEN not in log and account.tokens == [TOKEN]
    # A new flight changes nothing that exists yet, but the database is kept safe before anything changes.
    assert account.snapshots == [("ingest", f"duckbuild_deploy_{first}")]
    row = sql.execute("select * from flights").fetchone()
    assert (row["name"], row["path"], row["version"], row["deployed_run_id"]) == (
        "orders",
        "flights/orders",
        1,
        first,
    )
    assert str(row["flight_id"]) == account.flights["orders"]
    assert account.versions[account.flights["orders"]][0] == {
        "source_code": "print('hi')\n",
        "requirements_txt": "duckdb==1.5.6\n",
    }

    second = deploy(worker, sql, env_id)
    assert "orders is up to date (version 1)" in log_text(sql, second)
    assert sql.execute("select deployed_run_id from flights").fetchone()["deployed_run_id"] == first

    write_flight(repo, "orders", source="print('bye')\n")
    third = deploy(worker, sql, env_id)
    assert "Updated orders: main.py (version 2)" in log_text(sql, third)
    assert len(account.snapshots) == 2  # The deploy that changed nothing took none.
    row = sql.execute("select version, deployed_run_id, deployed_sha from flights").fetchone()
    assert (row["version"], row["deployed_run_id"]) == (2, third)
    assert row["deployed_sha"] == git(repo, "rev-parse", "HEAD")

    git(repo, "rm", "-rq", "flights/orders")
    git(repo, "commit", "-qm", "gone")
    fourth = deploy(worker, sql, env_id)
    assert "orders is no longer in flights/. It stays deployed" in log_text(sql, fourth)
    assert sql.execute("select missing_since from flights").fetchone()["missing_since"] is not None
    assert "orders" in account.flights  # Never deleted from MotherDuck.


def test_flights_gone_from_the_repository_are_deleted(worker, sql, keys, repo, admin, monkeypatch):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    names = lambda: [r["name"] for r in sql.execute("select name from flights order by name")]  # noqa: E731
    for name in ("asked", "kept", "orders", "refused"):
        write_flight(repo, name)
    deploy(worker, sql, env_id)
    user = sql.execute("select id from users order by id limit 1").fetchone()["id"]

    # Gone from the account but still in the repository: the next deploy brings it back, so it stays listed.
    account.delete(account.flights["orders"])
    follow(worker)
    assert "orders" in names()

    git(repo, "rm", "-rq", "flights/asked", "flights/orders", "flights/refused")
    git(repo, "commit", "-qm", "gone")
    deploy(worker, sql, env_id)
    # A deploy in progress might be bringing one back.
    sql.execute("update runs set status = 'running' where id = (select max(id) from runs)")
    sql.execute("update run_steps set status = 'running' where run_id = (select max(id) from runs)")
    follow(worker)
    assert "orders" in names()
    sql.execute("update runs set status = 'success' where status = 'running'")
    follow(worker)
    assert names() == ["asked", "kept", "refused"]  # In neither place, so it's removed by itself.
    assert sql.execute("select 1 from audit_log where action = 'flight.remove'").fetchone()
    assert "asked" in account.flights  # Still in the account, and no one asked.

    operations.delete_flight(sql, sql.execute("select * from flights where name = 'asked'").fetchone(), user)
    follow(worker)
    assert names() == ["kept", "refused"] and set(account.flights) == {"kept", "refused"}

    def refuse(flight_id):
        raise RunError("Not allowed.")

    monkeypatch.setattr(account, "delete", refuse)
    operations.delete_flight(
        sql, sql.execute("select * from flights where name = 'refused'").fetchone(), user
    )
    follow(worker)
    row = sql.execute(
        "select delete_requested_by, delete_error from flights where name = 'refused'"
    ).fetchone()
    assert row == {"delete_requested_by": None, "delete_error": "Not allowed."}


def test_deploy_takes_over_refuses_and_reports(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    # Pushed by hand with the CLI before: Duckbuild takes it over rather than making a second one.
    account.create("orders", {"source_code": "old"})
    write_flight(repo, "orders")
    write_flight(repo, "events")
    write_flight(repo, "broken", meta=[])
    # Another environment deploying as the same account owns the name "events".
    connection = sql.execute("select connection_id from environments where id = %s", (env_id,)).fetchone()
    other = flights_env(sql, keys, slug="other")
    sql.execute(
        "update environments set connection_id = %s where id = %s", (connection["connection_id"], other)
    )
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'events', 'flights/events', %s)",
        (other, str(uuid.uuid4())),
    )

    run_id = deploy(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't read flights/broken: flight.metadata.json must be a JSON object." in log
    assert "Taking over orders, which ingest_sa already has in MotherDuck." in log
    assert "Updated orders: main.py, requirements.txt (version 2)" in log
    assert "Didn't deploy events: Other already deploys a flight by that name as ingest_sa." in log
    assert [
        r["name"] for r in sql.execute("select name from flights where environment_id = %s", (env_id,))
    ] == ["orders"]

    account.fail_create = "Binder Error: no"
    git(repo, "rm", "-rq", "flights/broken")
    git(repo, "commit", "-qm", "fix")
    write_flight(repo, "new_one")
    run_id = deploy(worker, sql, env_id)
    assert "Couldn't deploy new_one: Binder Error: no" in log_text(sql, run_id)


def test_a_push_starts_the_jobs_that_deploy_flights(sql, keys):
    env_id = flights_env(sql, keys)
    project = sql.execute("select project_id from environments where id = %s", (env_id,)).fetchone()[
        "project_id"
    ]
    shipping_job(sql, env_id, "deploy flights")
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "abc1234"})
    assert status == "done" and "queued 1 of 1 job." in message
    # One still waiting covers the next push too.
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "def5678"})
    assert "queued 0 of 1 job." in message
    deploys = sql.execute(
        "select r.trigger, r.kind, s.kind as step from runs r join run_steps s on s.run_id = r.id where r.environment_id = %s",
        (env_id,),
    ).fetchall()
    assert deploys == [{"trigger": "git", "kind": "job", "step": "deploy_flights"}]


# Following runs


def test_runs_are_followed_and_alert_on_changes(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'ops@example.com')", (env_id,)
    )
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    # History from before: read without alerting, even a failure.
    account.add_run("orders", "FAILED", exit_code=1, lines=["Traceback", "boom"])
    follow(worker)
    first = sql.execute("select * from flight_runs").fetchone()
    assert (first["status"], first["log"], first["is_scheduled"]) == ("failed", "Traceback\nboom", True)
    assert sql.execute("select count(*) as n from alerts where kind <> 'reminder'").fetchone()["n"] == 0
    assert sql.execute("select alert_state::text as s from flights").fetchone()["s"] == "failing"

    # Still failing: no new email. Then a run that ends with no exit code was interrupted, not failed.
    account.add_run("orders", "FAILED", exit_code=None)
    follow(worker)
    assert (
        sql.execute("select status from flight_runs order by run_number desc").fetchone()["status"]
        == "interrupted"
    )
    assert sql.execute("select count(*) as n from alerts where kind <> 'reminder'").fetchone()["n"] == 0

    number = account.add_run("orders", "RUNNING")
    follow(worker)
    assert sql.execute("select status, log from flight_runs where run_number = %s", (number,)).fetchone() == {
        "status": "running",
        "log": None,
    }
    account.finish("orders", number, "SUCCEEDED", exit_code=0, lines=[f"token {TOKEN} printed"])
    follow(worker)
    run = sql.execute("select status, log from flight_runs where run_number = %s", (number,)).fetchone()
    assert run == {"status": "succeeded", "log": "token **** printed"}
    alert = sql.execute(
        "select kind, subject, body, flight_id from alerts where kind <> 'reminder'"
    ).fetchone()
    assert alert["kind"] == "recovery" and alert["subject"].endswith("Recovered: orders in Main › Ingest")
    assert "Run #3 succeeded on its schedule. It's the first success since run #1 failed" in alert["body"]

    account.add_run("orders", "FAILED", exit_code=1, lines=["oops"])
    follow(worker)
    alert = sql.execute("select kind, subject, body from alerts order by id desc").fetchone()
    assert alert["kind"] == "failure" and "Failed: orders in Main › Ingest" in alert["subject"]
    assert "failed with exit code 1" in alert["body"] and "oops" in alert["body"]
    to = sql.execute("select email from alert_deliveries order by id desc").fetchone()
    assert to["email"] == "ops@example.com"


def test_older_runs_are_read_a_page_at_a_time(worker, sql, keys, repo, monkeypatch):
    monkeypatch.setattr(flight_work, "RUNS_READ", 2)
    monkeypatch.setattr(flight_work, "OLDER_RUNS_READ", 3)
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'ops@example.com')", (env_id,)
    )
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    # As if the flight had been taken over from MotherDuck with a history of its own.
    sql.execute("delete from flight_runs")
    sql.execute("update flights set checked_at = null")
    for _ in range(6):
        account.add_run("orders", "FAILED", exit_code=1)

    def numbers():
        return [
            r["run_number"] for r in sql.execute("select run_number from flight_runs order by run_number")
        ]

    def offset():
        return sql.execute("select older_runs_offset from flights").fetchone()["older_runs_offset"]

    # The newest runs come in as ever, with logs; then the first page of older ones, without.
    follow(worker)
    assert numbers() == [4, 5, 6] and offset() == 3
    logs = {r["run_number"]: r["log"] for r in sql.execute("select run_number, log from flight_runs")}
    assert logs == {4: None, 5: "hello", 6: "hello"}

    # A run started meanwhile pushes the older ones down: the next page overlaps, and nothing is skipped. A
    # running one waits for the newest runs' reading.
    account.add_run("orders", "RUNNING")
    follow(worker)
    assert numbers() == [2, 3, 4, 5, 6, 7] and offset() == 6

    # A short page is the last.
    follow(worker)
    assert numbers() == [1, 2, 3, 4, 5, 6, 7]
    assert offset() is None
    assert sql.execute("select log from flight_runs where run_number = 1").fetchone()["log"] is None
    assert sql.execute("select count(*) as n from alerts where kind <> 'reminder'").fetchone()["n"] == 0

    # Once it has them all, only the newest are read.
    calls = []
    runs = account.runs
    account.runs = lambda flight_id, limit=20, offset=0: (
        calls.append(offset) or runs(flight_id, limit, offset)
    )
    follow(worker)
    assert calls == [0]


def test_runs_started_and_cancelled_from_duckbuild(worker, sql, keys, repo, admin):
    account = FakeAccount()
    account.run_result = None
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    flight = sql.execute("select * from flights").fetchone()
    user = sql.execute("select id from users order by id limit 1").fetchone()["id"]

    run_id = operations.start_flight(sql, flight, user)
    assert sql.execute("select status, started_by from flight_runs").fetchone() == {
        "status": "requested",
        "started_by": "Ada",
    }
    follow(worker)
    run = sql.execute("select * from flight_runs where id = %s", (run_id,)).fetchone()
    assert (run["status"], run["run_number"], run["is_scheduled"]) == ("pending", 1, False)
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 1  # Not recorded twice.

    assert operations.cancel_flight_run(sql, run_id, user) == "pending"
    follow(worker)
    assert account.cancelled == [(account.flights["orders"], 1)]
    assert not sql.execute("select cancel_requested from flight_runs").fetchone()["cancel_requested"]

    # One that hasn't started yet is simply cancelled.
    waiting = operations.start_flight(sql, flight, user)
    assert operations.cancel_flight_run(sql, waiting, user) == "cancelled"
    follow(worker)
    assert (
        sql.execute("select status from flight_runs where id = %s", (waiting,)).fetchone()["status"]
        == "cancelled"
    )


# Pages


def test_flight_pages(app, admin, sql, keys, worker, repo):
    browser, _ = admin
    browser.post(
        "/admin/connections",
        data={"name": "Flights", "username": "ingest_sa", "token": "md_flights_token_1"},
    )
    main = sql.execute("select * from projects where slug = 'main'").fetchone()
    saved = browser.post(
        "/admin/projects/main",
        data={
            **{k: main[k] or "" for k in ("name", "slug", "repo_url", "dbt_project_dir")},
            "flights_dir": "/pipelines/",
        },
    )
    assert saved.status_code == 200, saved.text
    response = browser.post("/projects/main/environments", data=FLIGHTS)
    assert response.status_code in (200, 303), response.text
    env = sql.execute(
        "select e.id, p.flights_dir from environments e join projects p on p.id = e.project_id"
        " where e.slug = 'ingest'"
    ).fetchone()
    assert env["flights_dir"] == "pipelines"
    page = browser.get("/main/ingest").text
    assert "Nothing deployed yet" in page and "<code>pipelines/</code>" in page

    response = browser.post("/main/ingest/deploy", follow_redirects=False)
    run_id = int(response.headers["location"].rsplit("/", 1)[1])
    assert run_row(sql, run_id)["kind"] == "job"
    assert "Deploy Flights" in browser.get(f"/main/runs/{run_id}").text

    sql.execute(
        "insert into flights (environment_id, name, path, flight_id, version) values (%s, 'orders', 'pipelines/orders',"
        " %s, 3)",
        (env["id"], str(uuid.uuid4())),
    )
    page = browser.get("/main/ingest").text
    assert 'href="/ingest/flights/orders"' in page or 'href="/main/ingest/flights/orders"' in page
    page = browser.get("/main/ingest/flights/orders").text
    assert "No runs yet." in page and "Run Now" in page and "pipelines/orders" in page

    # A failing flight shows on the dashboard's Needs Attention card, linked to the run it started failing with.
    failed = sql.execute(
        "insert into flight_runs (flight_id, run_number, status, ended_at)"
        " select id, 7, 'failed', now() from flights returning id"
    ).fetchone()["id"]
    sql.execute("update flights set alert_state = 'failing', failing_since_id = %s", (failed,))
    page = " ".join(browser.get("/").text.split())
    # With one flights environment, it doesn't say which.
    assert (
        'Failing</span> <a href="/ingest/flights/orders">orders</a> <span class="muted">flight</span>' in page
    )
    assert f'href="/ingest/flights/orders/runs/{failed}">run #7</a>' in page
    sql.execute("update flights set alert_state = 'ok', failing_since_id = null")
    sql.execute("delete from flight_runs")

    # A new flight without a schedule is marked, and reminded about until it gets one or the reminder is dismissed.
    sql.execute("update flights set remind_to_schedule = true")
    page = browser.get("/main/ingest").text
    assert "Not Scheduled" in page and "New flight that nothing runs:" in page
    assert 'ingest/flights/orders#schedule"' in page
    browser.post("/main/ingest/schedule-reminders/dismiss")
    page = browser.get("/main/ingest").text
    assert "Not Scheduled" in page and "that nothing runs" not in page
    sql.execute("update flights set remind_to_schedule = true")
    browser.post("/main/ingest/flights/orders/schedule", data={"every": "daily", "at": "06:30"})
    page = browser.get("/main/ingest").text
    assert "Not Scheduled" not in page and "that nothing runs" not in page and "Daily at 06:30" in page
    assert not sql.execute("select remind_to_schedule from flights").fetchone()["remind_to_schedule"]
    sql.execute("delete from flight_schedules")

    response = browser.post("/main/ingest/flights/orders/run", follow_redirects=False)
    assert response.status_code == 303
    page = browser.get(response.headers["location"]).text
    assert "Starting" in page and "Started manually by Ada" in page and 'hx-trigger="every 2s"' in page
    browser.post(response.headers["location"] + "/cancel")
    assert sql.execute("select status from flight_runs").fetchone()["status"] == "cancelled"
    assert browser.get("/main/ingest/flights/nope").status_code == 404

    # Only a flight that's no longer in the repository can be deleted.
    assert "/flights/orders/delete" not in browser.get("/main/ingest").text
    assert browser.post("/main/ingest/flights/orders/delete").status_code == 404
    sql.execute("update flights set missing_since = now()")
    assert "/flights/orders/delete" in browser.get("/main/ingest").text
    page = browser.post("/main/ingest/flights/orders/delete").text
    assert "Deleting" in page and "/flights/orders/delete" not in page


def test_a_deploy_reminds_its_recipients_to_schedule_new_flights(worker, sql, keys, repo):
    from duckbuild import alerts

    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'team@example.com')", (env_id,)
    )
    write_flight(repo, "orders")
    write_flight(repo, "events")
    first = deploy(worker, sql, env_id)
    alert = sql.execute("select * from alerts where run_id = %s and kind = 'reminder'", (first,)).fetchone()
    assert alert["push_title"].startswith("New flights in") and alert["push_title"].endswith(
        "have no schedule"
    )
    assert f"Run #{first} created events and orders." in alert["push_body"]
    assert alert["link"].endswith("#flights")
    # Once one has a schedule, it's not named again; a deploy that creates nothing reminds no one.
    second = deploy(worker, sql, env_id)
    assert alerts.on_new_flights(sql, second, "http://x") is None


def test_the_flights_tab_lists_flights_as_the_jobs_tab_lists_jobs(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys)
    # A project without flights has no Flights tab.
    assert 'href="/flights"' not in browser.get("/runs").text
    assert 'href="/flights"' not in browser.get("/palette").text
    assert browser.get("/flights", follow_redirects=False).headers["location"] == "/runs"
    ingest_id = flights_env(sql, keys)
    page = browser.get("/flights").text
    assert "No flights deployed yet." in page and "Filter by Environment" not in page
    events_id = flights_env(
        sql, keys, slug="events", name="Events", raw_database="events", source_name="events"
    )
    ids = {}
    for env_id, name in ((ingest_id, "orders"), (ingest_id, "stock"), (events_id, "clicks")):
        ids[name] = sql.execute(
            "insert into flights (environment_id, name, path, flight_id) values (%s, %s, %s, %s) returning id",
            (env_id, name, f"flights/{name}", str(uuid.uuid4())),
        ).fetchone()["id"]
    orders = sql.execute(
        "insert into flight_runs (flight_id, run_number, status, started_by) values (%s, 7, 'succeeded', 'ingest_sa')"
        " returning id",
        (ids["orders"],),
    ).fetchone()["id"]
    clicks = sql.execute(
        "insert into flight_runs (flight_id, run_number, status, trigger) values (%s, 3, 'failed', 'schedule')"
        " returning id",
        (ids["clicks"],),
    ).fetchone()["id"]
    sql.execute("insert into flight_schedules (flight_id, cron) values (%s, '0 6 * * *')", (ids["orders"],))
    sql.execute(
        "insert into flight_schedules (flight_id, cron, enabled) values (%s, '0 6 * * *', false)",
        (ids["stock"],),
    )

    def rows(query=""):
        page = browser.get(f"/flights{query}").text
        return {
            re.search(r"/flights/(\w+)\"", row).group(1): row
            for row in page.split("<tbody>")[1].split("</tbody>")[0].split("<tr")[1:]
        }

    page = browser.get("/flights").text
    assert 'href="/flights" aria-current="page"' in page and 'href="/runs" aria-current="page"' not in page
    listed = rows()
    assert list(listed) == ["clicks", "orders", "stock"]
    assert f"/ingest/flights/orders/runs/{orders}" in listed["orders"] and "<time" in listed["orders"]
    assert "Paused" in listed["stock"] and "Never" in listed["stock"]
    assert f"/runs/{clicks}" in listed["clicks"] and "Not Scheduled" in listed["clicks"]
    assert 'action="/events/flights/clicks/run"' in listed["clicks"]
    assert list(rows("?environment=ingest")) == ["orders", "stock"]
    # Production's flights come first, whatever its name.
    sql.execute("update environments set production = (id = %s)", (ingest_id,))
    assert list(rows()) == ["orders", "stock", "clicks"]
    assert 'href="/flights"' in browser.get("/palette").text
    # With two, the dashboard says which environment each flight is in.
    sql.execute(
        "update flights set alert_state = 'failing', failing_since_id = %s where id = %s",
        (clicks, ids["clicks"]),
    )
    page = " ".join(browser.get("/").text.split())
    assert '<span class="muted">flight in Events</span>' in page


def test_an_environment_called_flights_keeps_its_pages_beside_the_tab(admin, sql, keys):
    """Its slug is from before the app had a page at /flights, so its own pages are at the full path."""
    browser, _ = admin
    env_id = flights_env(sql, keys, slug="flights", name="Flights")
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env_id, str(uuid.uuid4())),
    )
    page = browser.get("/flights").text
    assert 'href="/main/flights"' in page and 'href="/main/flights/flights/orders"' in page
    assert "<h1>Flights" in browser.get("/main/flights").text
    assert "orders" in browser.get("/main/flights/flights/orders").text
    form = browser.get("/main/flights/settings").text
    assert 'action="/main/flights"' in form
    # Its settings still save, though a new environment can't take the word.
    from tests.test_api import ENV

    data = {
        **ENV,
        "slug": "flights",
        "name": "Old Flights",
        "raw_database": "ingest",
        "source_name": "ingest",
    }
    saved = browser.post("/main/flights", data=data, follow_redirects=False)
    assert "own pages, so it can" not in saved.text
    assert saved.status_code == 303 and saved.headers["location"].startswith("/main/flights/settings")
    made = browser.post("/projects/main/environments", data={**data, "name": "Another"})
    assert made.status_code == 422 and "own pages, so it can" in made.text
    assert browser.post("/main/flights/delete", data={"confirm": "flights"}).status_code == 200
    assert sql.execute("select count(*) as n from environments where slug = 'flights'").fetchone()["n"] == 0


def _env(busy=False, soon=False, minutes=60, crons=()):
    return {"busy": busy, "soon": soon, "flight_check_minutes": minutes, "crons": list(crons)}


def test_an_idle_environment_is_read_only_as_often_as_it_asks():
    noon = datetime(2026, 12, 15, 12, 0, 10, tzinfo=UTC).timestamp()
    assert flight_work.due(_env(), None, noon)
    assert not flight_work.due(_env(), noon, noon + 59 * 60)
    assert flight_work.due(_env(), noon, noon + 60 * 60)
    assert flight_work.due(_env(minutes=1), noon, noon + 60)
    # A run going is read every few seconds, and a connection a job keeps awake once a minute.
    assert flight_work.due(_env(busy=True), noon, noon + 5)
    assert not flight_work.due(_env(soon=True), noon, noon + 30)
    assert flight_work.due(_env(soon=True), noon, noon + 60)


def test_a_scheduled_flight_is_looked_for_after_it_is_due():
    # MotherDuck's schedule starts it on the hour, in UTC.
    crons = ["0 * * * *"]
    after_noon = datetime(2026, 12, 15, 12, 6, tzinfo=UTC).timestamp()
    one = datetime(2026, 12, 15, 13, 0, 0, tzinfo=UTC).timestamp()
    assert not flight_work.due(_env(crons=crons), after_noon, one + 29)
    assert flight_work.due(_env(crons=crons), after_noon, one + 30)
    # Looked for again five minutes on, in case it started late, and then not until it's next due.
    assert not flight_work.due(_env(crons=crons), one + 30, one + 299)
    assert flight_work.due(_env(crons=crons), one + 30, one + 300)
    assert not flight_work.due(_env(crons=crons), one + 300, one + 3600 + 29)


def test_idle_flights_are_not_read_every_minute(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    follow(worker)
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    worker.flights_checked[env_id] -= 120
    flight_work.follow(worker)
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 0
    # Once its interval has passed, the run is read.
    worker.flights_checked[env_id] -= 60 * 60
    flight_work.follow(worker)
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 1
