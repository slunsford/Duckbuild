import json
import threading
import time
from datetime import UTC
from pathlib import Path

import pytest
import yaml
from psycopg.types.json import Jsonb

from duckbuild import runs, sealing, steps
from tests.conftest import git, install_dbt

TOKEN = "md_service_token_9f8e7d6c"


def set_behaviour(repo: Path, **behaviour) -> None:
    (repo / "transform" / "fake_dbt.json").write_text(json.dumps(behaviour))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "behaviour")


def make_env(sql, keys, slug="prod", no_token=False, **overrides) -> int:
    secret = (
        None
        if no_token
        else sql.execute(
            "insert into secrets (purpose, sealed, hint) values ('t', %s, '') returning id",
            (sealing.seal(keys.public, TOKEN),),
        ).fetchone()["id"]
    )
    project = sql.execute("select id from projects order by id limit 1").fetchone()
    if project is None:
        project = sql.execute(
            "insert into projects (slug, name, repo_url) values ('main', 'Main', '') returning id"
        ).fetchone()
    connection = sql.execute(
        "insert into connections (name, username, token_secret_id) values (%s, %s, %s) returning id",
        (f"{slug} connection", f"{slug}_sa", secret),
    ).fetchone()["id"]
    values = {
        "slug": slug,
        "name": slug.title(),
        "project_id": project["id"],
        "connection_id": connection,
        "ref_kind": "branch",
        "ref_name": "main",
        "target_database": f"analytics_{slug}",
        "dbt_target": slug,
        "dbt_version": "2.0.0",
        **overrides,
    }
    env_id = sql.execute(
        f"insert into environments ({', '.join(values)})"
        f" values ({', '.join(['%s'] * len(values))}) returning id",
        list(values.values()),
    ).fetchone()["id"]
    sql.execute(
        "insert into environment_sources (environment_id, position, reads, alias, source) values"
        " (%s, 0, 'database', 'ingest', 'md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11')",
        (env_id,),
    )
    return env_id


def make_job(sql, env_id, **overrides) -> int:
    values = {"environment_id": env_id, "name": "Nightly", "steps": ["build"], **overrides}
    values["steps"] = Jsonb([steps.record(line) for line in values["steps"]])
    return sql.execute(
        f"insert into jobs ({', '.join(values)}) values ({', '.join(['%s'] * len(values))}) returning id",
        list(values.values()),
    ).fetchone()["id"]


def shipping_job(sql, env_id, step: str, **overrides) -> int:
    """A job that deploys flights, or publishes guides or dives, when what the environment follows moves."""
    return make_job(sql, env_id, name=step.title(), steps=[step], on_merges_and_releases=True, **overrides)


def run_row(sql, run_id):
    return sql.execute("select *, status::text as status from runs where id = %s", (run_id,)).fetchone()


def log_text(sql, run_id) -> str:
    return "\n".join(
        r["line"] for r in sql.execute("select line from run_logs where run_id = %s order by seq", (run_id,))
    )


def task_log(sql, task_id) -> str:
    return "\n".join(
        r["line"]
        for r in sql.execute("select line from task_logs where task_id = %s order by seq", (task_id,))
    )


def task_row(sql, task_id):
    return sql.execute("select *, status::text as status from tasks where id = %s", (task_id,)).fetchone()


def test_successful_build(worker, sql, keys, repo):
    env_id = make_env(sql, keys)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, steps=["build --select tag:daily"]), "manual")
    assert worker.run_once()

    run = run_row(sql, run_id)
    assert run["status"] == "success", log_text(sql, run_id)
    assert run["git_sha"] == git(repo, "rev-parse", "HEAD") and run["git_ref"] == "main"

    log = log_text(sql, run_id)
    assert "$ dbt build --select tag:daily --target prod\n" in log + "\n"
    shown = [line for line in log.splitlines() if line.startswith("$ ")]
    assert shown == [
        "$ dbt build --select tag:daily --target prod"
    ]  # dbt still gets the paths; the log doesn't show them
    assert "Kept 3 artifacts: manifest.json, run_results.json, 1 metadata files" in log
    # The token reaches dbt as an environment variable but is masked in the log and absent from the profile.
    assert "token: ****" in log and TOKEN not in log
    assert "md:analytics_prod" in log and "alias: ingest" in log and "read_only: true" in log
    env_keys = next(line for line in log.splitlines() if line.startswith("env keys:"))
    assert "MOTHERDUCK_TOKEN" in env_keys and "DUCKBUILD" not in env_keys
    # dbt v2 would warn on every command that it can't validate the semantic manifest without the dbt platform.
    assert "DBT_ENGINE_NO_WARN_SEMANTIC_MANIFEST_VALIDATION" in env_keys

    kept = worker.settings.artifacts_dir / "runs" / str(run_id)
    assert (kept / "manifest.json").is_file() and (kept / "metadata" / "nodes.parquet").is_file()
    nodes = sql.execute(
        "select unique_id, status from run_nodes where run_id = %s order by unique_id", (run_id,)
    ).fetchall()
    assert [n["status"] for n in nodes] == ["success", "pass"]
    assert sql.execute("select run_id from environment_state").fetchone()["run_id"] == run_id
    assert not (worker.settings.work_dir / "runs" / str(run_id)).exists()


def test_a_job_that_compares_defers_to_its_environments_latest_successful_run(worker, sql, keys):
    env_id = make_env(sql, keys)
    nightly = make_job(sql, env_id)
    first = runs.enqueue_job(sql, nightly, "manual")
    worker.run_once()
    changed = make_job(sql, env_id, name="Merge", steps=["build --select state:modified+"])
    second = runs.enqueue_job(sql, changed, "git")
    worker.run_once()

    run = run_row(sql, second)
    assert run["status"] == "success" and run["defer_run_id"] == first
    assert f"$ dbt build --select state:modified+ --target prod --state <run {first}> --defer" in log_text(
        sql, second
    )

    # A build that compares nothing reads what's already where it builds.
    third = runs.enqueue_job(sql, nightly, "manual")
    worker.run_once()
    assert run_row(sql, third)["defer_run_id"] is None and "--defer" not in log_text(sql, third)


def test_a_pull_request_defers_and_attaches_its_environments_database(worker, sql, keys):
    """Unbuilt models resolve to the environment's relations, so its database must be attached."""
    calls = []
    worker.prepare_account = lambda token, target, attachments, work_dir: (
        calls.append([a["alias"] for a in attachments]) or []
    )
    env_id = make_env(sql, keys)
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    # The environment's own build attaches only what the environment does.
    assert calls == [["ingest"]]

    # A pull request's build into a database of its own defers, whatever its steps.
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 'Faster', 'https://example.com/7', 'abc', 'open' from environments where id = %s",
        (env_id,),
    )
    pr = runs.enqueue_job(sql, make_job(sql, env_id, name="PR"), "ci")
    sql.execute(
        "update runs set database_override = 'analytics_prod_pr_7', pr_number = 7 where id = %s", (pr,)
    )
    worker.run_once()
    assert calls[-1] == ["analytics_prod", "ingest"]
    assert {"path": "md:analytics_prod", "alias": "analytics_prod"} in printed_attachments(sql, pr)


def printed_attachments(sql, run_id):
    """The attachments in the profile the fake dbt printed for the run's last step."""
    line = [x for x in log_text(sql, run_id).splitlines() if x.startswith("profile: ")][-1]
    profile = yaml.safe_load(json.loads(line.removeprefix("profile: ")))
    [outputs] = [p["outputs"] for p in profile.values()]
    [output] = outputs.values()
    return output["attach"]


def test_defer_without_state_runs_without_it(worker, sql, keys):
    job = make_job(sql, make_env(sql, keys), steps=["build --select state:modified+"])
    run_id = runs.enqueue_job(sql, job, "git")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert "has no successful run to defer to yet" in log_text(sql, run_id)


def test_a_build_that_ends_after_its_environment_moved_isnt_its_state(worker, sql, keys):
    env_id = make_env(sql, keys)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    prepare = worker.prepare_account

    def move_meanwhile(*args):
        sql.execute("update environments set target_database = 'elsewhere' where id = %s", (env_id,))
        return prepare(*args)

    worker.prepare_account = move_meanwhile
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert sql.execute("select 1 from environment_state").fetchone() is None


def test_pinned_dbt_with_newer_duckdb_refuses_to_start(worker, sql, keys):
    install_dbt(worker.settings.dbt_dir, "2.1.0", "1.6.0")
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, dbt_version="2.1.0")), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "error"
    assert "bundles DuckDB 1.6.0, newer than MotherDuck supports (1.5.6)" in run["error"]
    assert "fake dbt" not in log_text(sql, run_id)


def test_pinned_dbt_with_older_duckdb_runs(worker, sql, keys):
    install_dbt(worker.settings.dbt_dir, "2.0.0-rc1", "1.4.2")
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, dbt_version="2.0.0-rc1")), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "success" and (run["dbt_version"], run["duckdb_version"]) == (
        "2.0.0-rc1",
        "1.4.2",
    )


def test_unpinned_dbt_uses_the_instances(worker, sql, keys):
    install_dbt(worker.settings.dbt_dir, "2.0.10", "1.5.4")
    sql.execute("update instance set dbt_version = '2.0.10'")
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, dbt_version=None)), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "success" and (run["dbt_version"], run["duckdb_version"]) == ("2.0.10", "1.5.4")
    assert "Using dbt 2.0.10 (default), which bundles DuckDB 1.5.4" in log_text(sql, run_id)


def test_parse_needs_no_token(worker, sql, keys):
    env_id = make_env(sql, keys, no_token=True)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, steps=["parse"]), "git")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert "token: <none>" in log_text(sql, run_id)
    # A parse doesn't become the environment's state.
    assert sql.execute("select count(*) as n from environment_state").fetchone()["n"] == 0


def test_dbt_failure_and_release_resolution(worker, sql, keys, repo):
    set_behaviour(repo, exit=1)
    env_id = make_env(sql, keys, ref_kind="release", ref_name=None)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    # The release tag points at the first commit, before the behaviour change, so it succeeds.
    assert run["git_ref"] == "tags/v1.0.0" and run["status"] == "success"

    sql.execute("update environments set ref_kind = 'branch', ref_name = 'main' where id = %s", (env_id,))
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, name="Again"), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "failed" and run["exit_code"] == 1
    assert (
        sql.execute(
            "select status from run_nodes where run_id = %s and unique_id like 'model.%%'", (run_id,)
        ).fetchone()["status"]
        == "error"
    )


def test_dbt_killed_by_the_system(worker, sql, keys, repo):
    set_behaviour(repo, killed=True)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "error" and run["exit_code"] == -9
    assert "most likely because the host ran out of memory" in run["error"]
    assert "killed by the system (SIGKILL)" in log_text(sql, run_id)


def test_results_show_as_nodes_finish(worker, sql, keys, repo):
    """Each node's result is recorded as dbt finishes it, then filled in from run_results.json."""
    set_behaviour(repo, sleep=30)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    deadline = time.monotonic() + 20
    live = []
    while not live and time.monotonic() < deadline:
        time.sleep(0.1)
        live = sql.execute(
            "select unique_id, status, execution_time, message from run_nodes where run_id = %s", (run_id,)
        ).fetchall()
    assert live == [
        {"unique_id": "model.analytics.orders", "status": "success", "execution_time": 1.25, "message": None}
    ]
    assert run_row(sql, run_id)["status"] == "running"
    step = sql.execute("select node_total from run_steps where run_id = %s", (run_id,)).fetchone()
    assert step == {"node_total": 2}
    # One log file however long it gets: the feed would lose its place in a new one. The log is saved every so often, so
    # a result can show before the lines printed ahead of it.
    while "DBT_LOG_FILE_MAX_BYTES" not in (log := log_text(sql, run_id)) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert "DBT_LOG_FILE_MAX_BYTES" in log
    runs.request_cancel(sql, run_id)
    thread.join(timeout=20)
    assert not thread.is_alive()


def test_finished_results_replace_live_ones(worker, sql, keys):
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    row = sql.execute(
        "select execution_time, message from run_nodes where run_id = %s and unique_id = 'model.analytics.orders'",
        (run_id,),
    ).fetchone()
    assert row == {"execution_time": 1.5, "message": "OK"}


def test_rows_are_counted_in_the_tables_a_step_built(worker, sql, keys):
    """dbt's DuckDB adapter says 0 rows for every model, so the worker counts each table it built."""
    asked = []

    def count_rows(token, relations, work_dir):
        asked.append(relations)
        return {r: 1234 for r in relations}

    worker.count_rows = count_rows
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    nodes = sql.execute(
        "select unique_id, detail->>'relation' as relation, (detail->>'rows')::bigint as rows from run_nodes"
        " where run_id = %s and resource_type = 'model'",
        (run_id,),
    ).fetchall()
    assert asked == [["analytics_prod.main.orders"]]
    assert [n["rows"] for n in nodes] == [1234]


def test_killed_step_keeps_what_finished(worker, sql, keys, repo):
    set_behaviour(repo, killed=True)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    nodes = sql.execute("select unique_id, status from run_nodes where run_id = %s", (run_id,)).fetchall()
    assert nodes == [{"unique_id": "model.analytics.orders", "status": "success"}]


def test_missing_ref(worker, sql, keys):
    env_id = make_env(sql, keys, ref_name="nope")
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    assert "refs/heads/nope doesn't exist" in run_row(sql, run_id)["error"]


def test_one_run_at_a_time_per_environment(worker, sql, keys):
    prod, staging = make_env(sql, keys), make_env(sql, keys, slug="staging")
    a = runs.enqueue_job(sql, make_job(sql, prod), "manual")
    b = runs.enqueue_job(sql, make_job(sql, prod, name="Second"), "manual")
    c = runs.enqueue_job(sql, make_job(sql, staging), "manual")

    assert worker.claim(sql)[1]["id"] == a
    # b waits for a; c is in another environment, so it can start.
    assert worker.claim(sql)[1]["id"] == c
    assert worker.claim(sql) is None
    assert run_row(sql, b)["status"] == "queued"


def test_cancel_running_run(worker, sql, keys, repo):
    set_behaviour(repo, sleep=30)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    deadline = time.monotonic() + 20
    while "fake dbt" not in log_text(sql, run_id) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert runs.request_cancel(sql, run_id) == "running"
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert run_row(sql, run_id)["status"] == "cancelled"


def test_cancel_queued_run(sql, keys, worker):
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    assert runs.request_cancel(sql, run_id) == "cancelled"
    assert not worker.run_once()


def test_stale_runs_are_reaped(worker, sql, keys):
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    sql.execute(
        "update runs set status = 'running', heartbeat_at = now() - interval '5 minutes' where id = %s",
        (run_id,),
    )
    worker.reap_stale(sql)
    assert run_row(sql, run_id)["status"] == "error"


def test_steps_run_in_order_and_stop_at_the_first_failure(worker, sql, keys, repo):
    env_id = make_env(sql, keys)
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()  # Gives the next run something to defer to.

    job = make_job(
        sql, env_id, name="Changed", steps=["deps", "source freshness", "build -s state:modified+", "test"]
    )
    run_id = runs.enqueue_job(sql, job, "manual")
    set_behaviour(repo, fail_on="build")
    worker.run_once()

    run = run_row(sql, run_id)
    assert run["status"] == "failed"
    rows = sql.execute(
        "select args, status::text as status from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    assert [(r["args"][0], r["status"]) for r in rows] == [
        ("deps", "success"),
        ("source", "success"),
        ("build", "failed"),
        ("test", "skipped"),
    ]
    log = log_text(sql, run_id)
    # Our flags go after nested commands, and only deferrable steps get --state and --defer.
    assert "$ dbt source freshness --target prod\n" in log + "\n"
    assert "$ dbt deps --target prod\n" in log + "\n"
    defer_lines = [line for line in log.splitlines() if line.startswith("$ ") and "--defer" in line]
    assert len(defer_lines) == 1 and defer_lines[0].startswith("$ dbt build")
    # Results from each step are kept apart, so a model in two steps doesn't collide.
    steps_with_nodes = sql.execute(
        "select distinct step from run_nodes where run_id = %s order by step", (run_id,)
    ).fetchall()
    assert [r["step"] for r in steps_with_nodes] == [1, 2, 3]
    assert (
        worker.settings.artifacts_dir / "runs" / str(run_id) / "steps" / "3" / "run_results.json"
    ).is_file()


def test_offline_steps_need_no_token(worker, sql, keys):
    env_id = make_env(sql, keys, no_token=True)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, steps=["deps", "parse"]), "git")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"


def test_account_is_prepared_before_dbt_runs(worker, sql, keys):
    calls = []

    def prepare(token, target, attachments, work_dir):
        calls.append((token, target, [a["alias"] for a in attachments]))
        return ["Created the database analytics_prod", "Attached the share raw for raw"]

    worker.prepare_account = prepare
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    assert calls == [(TOKEN, "analytics_prod", ["ingest"])]
    log = log_text(sql, run_id)
    assert (
        "Created the database analytics_prod for prod_sa" in log
        and "Attached the share raw for raw for prod_sa" in log
    )
    assert log.index("Created the database") < log.index("$ dbt build")


def test_offline_runs_dont_touch_motherduck(worker, sql, keys):
    calls = []
    worker.prepare_account = lambda *args: calls.append(args) or []
    runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, no_token=True), steps=["parse"]), "git")
    worker.run_once()
    assert calls == []


def test_probe_works_with_a_relative_dbt_path(worker, tmp_path, monkeypatch):
    from duckbuild.worker import versions

    monkeypatch.chdir(tmp_path)
    assert versions.bundled_duckdb(Path("dbt/2.0.0/dbt")) == "1.5.6"


def test_deps_runs_first_when_the_project_declares_packages(worker, sql, keys, repo):
    (repo / "transform" / "packages.yml").write_text("packages:\n  - package: dbt-labs/dbt_utils\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "packages")
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys), steps=["seed", "build"]), "manual")
    worker.run_once()

    assert run_row(sql, run_id)["status"] == "success"
    rows = sql.execute(
        "select position, args, status::text as status from run_steps where run_id = %s order by position",
        (run_id,),
    ).fetchall()
    assert [(r["position"], r["args"][0], r["status"]) for r in rows] == [
        (1, "deps", "success"),
        (2, "seed", "success"),
        (3, "build", "success"),
    ]
    log = log_text(sql, run_id)
    assert "Step 1 of 3 (installs the project's packages" in log
    assert log.index("$ dbt deps") < log.index("$ dbt seed") < log.index("$ dbt build")


def test_deps_isnt_doubled_or_added_without_packages(worker, sql, keys, repo):
    env = make_env(sql, keys)
    plain = runs.enqueue_job(sql, make_job(sql, env, name="Plain"), "manual")
    worker.run_once()
    assert [r["args"][0] for r in sql.execute("select args from run_steps where run_id = %s", (plain,))] == [
        "build"
    ]

    (repo / "transform" / "packages.yml").write_text("packages: []\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "packages")
    explicit = runs.enqueue_job(sql, make_job(sql, env, name="Explicit", steps=["deps", "build"]), "manual")
    worker.run_once()
    args = [
        r["args"][0]
        for r in sql.execute("select args from run_steps where run_id = %s order by position", (explicit,))
    ]
    assert args == ["deps", "build"]


def test_schema_reaches_the_profile_only_when_set(worker, sql, keys):
    plain = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    assert "schema:" not in next(
        line for line in log_text(sql, plain).splitlines() if line.startswith("profile:")
    )

    staged = runs.enqueue_job(
        sql, make_job(sql, make_env(sql, keys, slug="staging", dbt_schema="staging")), "manual"
    )
    worker.run_once()
    assert "schema: staging" in next(
        line for line in log_text(sql, staged).splitlines() if line.startswith("profile:")
    )


def test_the_duckdb_client_can_read_timestamps_with_time_zones():
    # MotherDuck answers SHOW GRANTS ON SHARE with granted_at as a TIMESTAMP WITH TIME ZONE, and the DuckDB client
    # needs pytz to turn one into Python. Without it, reconcile couldn't read any account that owns a share.
    import duckdb

    with duckdb.connect() as conn:
        (granted_at,) = (
            conn.execute("select timestamptz '2026-11-18 12:00:00+00' as granted_at").fetchone() or ()
        )
    assert granted_at.utcoffset() is not None


def test_each_motherduck_account_gets_its_own_duckdb_instance(monkeypatch, tmp_path):
    # DuckDB keeps one instance per path in a process, so two accounts on plain `md:` collide. Each account's
    # path has to differ, stay the same between its own connections, and never contain the token.
    from duckbuild.worker import motherduck

    opened = []
    real_connect = motherduck.duckdb.connect

    def fake(path, config):
        opened.append((path, config))
        return real_connect()

    monkeypatch.setattr(motherduck.duckdb, "connect", fake)
    for token in ("md_flights_token", "md_prod_token", "md_flights_token"):
        motherduck.connect(token, tmp_path).close()
    paths = [path for path, _ in opened]
    assert paths[0] != paths[1] and paths[0] == paths[2]
    assert all(path.startswith("md:?session_name=") and "token" not in path for path in paths)
    assert opened[1][1]["motherduck_token"] == "md_prod_token"


def test_a_motherduck_session_never_relies_on_a_default_database(monkeypatch, tmp_path):
    # `md:` starts in the account's my_db. An account without one starts in no catalog, and every query fails
    # with `Catalog "" does not exist`, so each session works in a local catalog of its own.
    from duckbuild.worker import motherduck

    real_connect = motherduck.duckdb.connect
    monkeypatch.setattr(motherduck.duckdb, "connect", lambda path, config: real_connect())
    with motherduck.connect("md_flights_token", tmp_path) as conn:
        assert conn.execute("select current_database()").fetchone() == (motherduck.LOCAL,)


class FakeAccountConnection:
    """A MotherDuck account as prepare_account sees it, in a local DuckDB: what it owns, what's attached and from
    where, and what's shared with it. Attaching a share is recorded, not done."""

    def __init__(self, attached=(), shared=()):
        import duckdb

        self.db = duckdb.connect()
        self.attached: list[str] = []
        self.db.execute("create schema md_information_schema")
        self.db.execute("create table md_information_schema.databases as select 'analytics_dev' as name")
        self.db.execute("create table md_information_schema.shared_with_me (name varchar, url varchar)")
        for name, url in shared:
            self.db.execute("insert into md_information_schema.shared_with_me values (?, ?)", [name, url])
        self.db.execute("create table attached_shares (alias varchar, url varchar)")
        for alias, url in attached:
            self.db.execute(f"attach ':memory:' as {alias}")
            self.db.execute("insert into attached_shares values (?, ?)", [alias, url])
        self.db.execute(
            "create macro MD_ALL_DATABASES() as table select alias, true as is_attached, 'MotherDuck share' as type,"
            " url as fully_qualified_name from attached_shares"
        )

    def execute(self, sql, params=None):
        if sql.startswith("attach '"):
            self.attached.append(sql)
            return self.db
        return self.db.execute(sql, params) if params else self.db.execute(sql)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()


OLD_SHARE = "md:_share/duckbuild/11111111-1111-4111-8111-111111111111"
NEW_SHARE = "md:_share/duckbuild/22222222-2222-4222-8222-222222222222"
HISTORY = {"alias": "duckbuild", "source": "md:duckbuild", "read_only": True, "url": NEW_SHARE}


def test_a_run_attaches_a_kept_share_from_its_owner_and_never_another_of_its_name(monkeypatch, tmp_path):
    from duckbuild.worker import motherduck
    from duckbuild.worker.errors import Blocked

    def prepare(account, attachments):
        monkeypatch.setattr(motherduck, "connect", lambda token, work_dir: account)
        return motherduck.prepare_account("t", "analytics_dev", attachments, tmp_path)

    # Shared from two accounts, it's attached from the URL of the share Duckbuild keeps.
    account = FakeAccountConnection(shared=[("duckbuild", OLD_SHARE), ("duckbuild", NEW_SHARE)])
    assert "Attached the share duckbuild as duckbuild" in prepare(account, [HISTORY])
    assert account.attached == [f"attach '{NEW_SHARE}' as \"duckbuild\""]

    # Attached already from another account, the run stops rather than read it.
    with pytest.raises(Blocked, match=f"duckbuild is attached from {OLD_SHARE}, not from {NEW_SHARE}"):
        prepare(FakeAccountConnection(attached=[("duckbuild", OLD_SHARE)]), [HISTORY])
    assert prepare(FakeAccountConnection(attached=[("duckbuild", NEW_SHARE)]), [HISTORY])

    # A share Duckbuild doesn't keep is attached only when one alone has its name.
    plain = {"alias": "ingest", "source": "md:ingest"}
    with pytest.raises(Blocked, match="2 shares named ingest are shared with it"):
        prepare(FakeAccountConnection(shared=[("ingest", OLD_SHARE), ("ingest", NEW_SHARE)]), [plain])
    account = FakeAccountConnection(shared=[("ingest", OLD_SHARE)])
    prepare(account, [plain])
    assert account.attached == [f"attach '{OLD_SHARE}' as \"ingest\""]


def test_nodes_keep_when_they_ran(worker, sql, keys):
    """The live feed's times from dbt's log, else run_results' timing, for the run's timeline."""
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    worker.run_once()
    nodes = sql.execute(
        "select unique_id, started_at, finished_at from run_nodes where run_id = %s order by unique_id",
        (run_id,),
    ).fetchall()
    times = {
        n["unique_id"]: (
            n["started_at"].astimezone(UTC).isoformat(),
            n["finished_at"].astimezone(UTC).isoformat(),
        )
        for n in nodes
    }
    assert times["model.analytics.orders"] == (
        "2026-12-16T08:26:02.250000+00:00",
        "2026-12-16T08:26:03.500000+00:00",
    )
    assert times["test.analytics.not_null_orders_id"] == (
        "2026-12-16T08:26:03.600000+00:00",
        "2026-12-16T08:26:03.800000+00:00",
    )
