"""A CI job that runs a pull request's flights and builds from what they loaded."""

import duckdb

from duckbuild import ci, diffs, runs, tasks
from duckbuild.worker import diff as data_diff
from tests.conftest import git
from tests.test_flight_deploys import DEV, branch, keyed_env, pr_run
from tests.test_flights import FakeAccount, deploy, write_flight
from tests.test_run_flights import LOADED, keep_sources, says
from tests.test_worker import log_text, make_job, run_row

STEPS = ("run flights --changed", "build --select state:modified+")


def pipeline(worker, sql, keys, repo, *steps: str):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(
        sql,
        keys,
        slug="prod",
        target_database="analytics",
        dbt_target="prod",
        dbt_version="2.0.0",
        source_name="raw",
    )
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, env_id)
    job_id = make_job(
        sql, env_id, name="CI", steps=list(steps or STEPS), on_pull_request=True, defer_environment_id=env_id
    )
    keep_sources(worker, sql, env_id, make_job(sql, env_id, name="Build"))
    profiles = []
    attachments = worker._run_attachments

    def seen(conn, run, env):
        found = attachments(conn, run, env)
        profiles.append(found)
        return found

    worker._run_attachments = seen
    return account, env_id, job_id, profiles


def test_the_build_reads_what_the_pull_requests_flights_loaded(worker, sql, keys, repo):
    account, env_id, _, profiles = pipeline(worker, sql, keys, repo)
    says(account, LOADED)
    sha = branch(repo, "faster", DEV, "print('faster')\n")
    run_id = pr_run(sql, env_id, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    run = run_row(sql, run_id)
    assert run["status"] == "success", log
    assert run["database_override"] == "analytics_pr_7" and run["raw_clone"] == "ingest_pr_7"
    raw = [a["source"] for a in profiles[0] if a["alias"] == "raw"]
    assert raw == ["md:ingest_pr_7"]
    assert "$ dbt build --select state:modified+ source:shop.orders+" in log

    # A push that changes nothing about its flights builds from the same clone.
    again = pr_run(sql, env_id, branch(repo, "same", DEV, "print('faster')\n"))
    profiles.clear()
    assert worker.run_once()
    log = log_text(sql, again)
    assert run_row(sql, again)["status"] == "success", log
    assert f"No flight has changed since run #{run_id} ran them" in log
    assert "source:shop.orders+" in log and len(account.clones) == 1
    assert [a["source"] for a in profiles[0] if a["alias"] == "raw"] == ["md:ingest_pr_7"]


def test_a_pull_request_that_changes_no_flights_reads_the_raw_database(worker, sql, keys, repo):
    account, env_id, _, profiles = pipeline(worker, sql, keys, repo)
    run_id = pr_run(sql, env_id, git(repo, "rev-parse", "HEAD"))
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert "changes no flights" in log_text(sql, run_id)
    assert account.clones == [] and run_row(sql, run_id)["raw_clone"] is None
    assert [a["source"] for a in profiles[0] if a["alias"] == "raw"] == ["md:ingest"]


def test_without_a_database_key_none_runs(worker, sql, keys, repo):
    account, env_id, _, _ = pipeline(worker, sql, keys, repo)
    sql.execute("update environments set flight_database_key = null where id = %s", (env_id,))
    run_id = pr_run(sql, env_id, branch(repo, "faster", DEV, "print('faster')\n"))
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "has no database config key" in log and account.clones == []


def test_a_failed_flight_stops_the_build(worker, sql, keys, repo):
    account, env_id, _, _ = pipeline(worker, sql, keys, repo)
    account.run_result = "FAILED"
    run_id = pr_run(sql, env_id, branch(repo, "broken", DEV, "raise SystemExit(1)\n"))
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "failed"
    assert "$ dbt" not in log_text(sql, run_id)
    # Nothing about the environment's own flights was touched.
    assert sql.execute("select count(*) as n from run_flight_runs").fetchone()["n"] == 0


def test_jobs_take_turns_with_a_pull_requests_clone_and_so_does_its_cleanup(worker, sql, keys, repo):
    _, env_id, _, _ = pipeline(worker, sql, keys, repo)
    other = make_job(sql, env_id, name="CI 2", steps=list(STEPS), on_pull_request=True)
    first = pr_run(sql, env_id, branch(repo, "faster", DEV, "print('faster')\n"))
    sha = run_row(sql, first)["pr_sha"]
    second = ci.enqueue_build(sql, other, 7, sha, None)
    assert worker.claim(sql)[1]["id"] == first
    assert worker.claim(sql) is None
    runs.request_cancel(sql, second)
    tasks.enqueue(sql, environment_id=env_id, kind="cleanup", trigger="ci", pr_number=7)
    assert worker.claim(sql) is None
    sql.execute("update runs set status = 'cancelled' where id = %s", (first,))
    assert worker.claim(sql)[0] == "tasks"


def test_cleanup_drops_the_build_and_the_clone(worker, sql, keys, repo):
    account, env_id, _, _ = pipeline(worker, sql, keys, repo)
    pr_run(sql, env_id, branch(repo, "faster", DEV, "print('faster')\n"))
    assert worker.run_once()
    sql.execute(
        "insert into pull_request_databases (project_id, pr_number, environment_id, name)"
        " select project_id, 7, id, 'analytics_pr_7' from environments where id = %s on conflict do nothing",
        (env_id,),
    )
    tasks.enqueue(
        sql,
        environment_id=env_id,
        kind="cleanup",
        trigger="ci",
        pr_number=7,
        database_override="analytics_pr_7",
    )
    dropped = []
    worker.drop_pr_database = lambda token, name, work_dir: dropped.append(name) or True
    assert worker.run_once()
    assert dropped == ["analytics_pr_7", "ingest_pr_7"] and len(account.deleted) == 1
    assert sql.execute("select count(*) as n from pull_request_databases").fetchone()["n"] == 0


# The data diff


def test_the_diff_starts_with_the_raw_tables(admin, worker, sql, keys, repo):
    account, env_id, _, _ = pipeline(worker, sql, keys, repo)
    says(account, LOADED)
    given = {}

    def local(token, entries, work_dir, should_stop, reads):
        given.update(entries=entries, reads=reads)
        conn = duckdb.connect()
        conn.execute("attach ':memory:' as ingest; attach ':memory:' as ingest_pr_7")
        conn.execute("create table ingest.orders as select range as id, 1 as amount from range(3)")
        conn.execute("create table ingest_pr_7.orders (id bigint primary key, amount integer)")
        conn.execute("insert into ingest_pr_7.orders select range, 1 from range(5)")
        return data_diff.compare_all(conn, entries, should_stop)

    worker.run_diff = local
    run_id = pr_run(sql, env_id, branch(repo, "faster", DEV, "print('faster')\n"))
    assert worker.run_once()
    diff = diffs.load(sql, run_id)
    [orders] = [m for m in diff["models"] if m["raw"]]
    assert diff["models"][0] is orders, log_text(sql, run_id)
    assert (orders["name"], orders["base_relation"], orders["head_relation"]) == (
        "main.orders",
        "ingest.main.orders",
        "ingest_pr_7.main.orders",
    )
    assert orders["primary_key"] == ["id"] and orders["key_source"] == "the table's primary key"
    assert orders["added_rows"] == 2 and diffs.headline(diff).startswith("1 of 1 raw table changed")
    # Views are copied as the build read them, and everything else reads the environment's own raw data.
    reads = given["reads"]
    assert {a["alias"]: a["source"] for a in reads.built}["raw"] == "md:ingest_pr_7"
    assert {a["alias"]: a["source"] for a in reads.attachments}["raw"] == "md:ingest"
    assert reads.copies == ["analytics_pr_7", "duckbuild_diff"]
    browser, _ = admin
    page = browser.get(f"/runs/{run_id}").text
    assert "Raw Table" in page and "added rows may only be newer data" in page


def test_a_raw_tables_key_comes_from_its_sources_tests():
    def test(kind):
        return {
            "resource_type": "test",
            "attached_node": None,
            "column_name": "id",
            "depends_on": {"nodes": ["source.shop.orders"]},
            "test_metadata": {"name": kind},
        }

    manifest = {
        "sources": {
            "source.shop.orders": {"database": "raw", "schema": "main", "identifier": "orders", "name": "o"}
        },
        "nodes": {"a": test("unique"), "b": test("not_null")},
    }
    [entry] = data_diff.raw_entries(manifest, ["ingest.main.orders"], "ingest", "raw", "ingest_pr_7")
    assert (entry["primary_key"], entry["key_source"]) == (["id"], "unique and not_null tests")


def test_a_view_is_copied_as_its_build_reads_it():
    conn = duckdb.connect()
    conn.execute(
        "attach ':memory:' as pr; create table pr.t as select 1 as id; create view pr.v as from pr.t"
    )
    entries = [
        {"name": "v", "view": True, "head_relation": ["pr", "main", "v"]},
        {"name": "gone", "view": True, "head_relation": ["pr", "main", "gone"]},
        {"name": "t", "head_relation": ["pr", "main", "t"]},
    ]
    v, gone, t = data_diff.copy_views(conn, entries, ["pr", "duckbuild_diff"])
    assert v["head_read"] == ["pr", "duckbuild_diff", "v__built"]
    assert "Couldn't read the view" in gone["problem"] and t == entries[2]
    [out] = data_diff.compare_all(conn, [gone])
    assert out["change"] == "error"
