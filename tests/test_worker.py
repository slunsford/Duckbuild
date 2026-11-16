import json
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conducktor import runs, sealing
from conducktor.worker import versions
from conducktor.worker.main import Worker

TOKEN = "md_service_token_9f8e7d6c"
GIT = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo: Path, *args: str) -> str:
    import os

    return subprocess.run(
        ["git", *args], cwd=repo, env={**os.environ, **GIT}, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    repo = tmp_path / "repo"
    (repo / "transform").mkdir(parents=True)
    (repo / "transform" / "dbt_project.yml").write_text("name: analytics\nprofile: analytics\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "tag", "v1.0.0")
    return repo


def set_behaviour(repo: Path, **behaviour) -> None:
    (repo / "transform" / "fake_dbt.json").write_text(json.dumps(behaviour))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "behaviour")


@pytest.fixture
def worker(settings, keys, tmp_path, repo, sql) -> Worker:
    dbt = tmp_path / "dbt" / "2.0.0" / "dbt"
    dbt.parent.mkdir(parents=True)
    dbt.write_text(f"#!{sys.executable}\n" + (Path(__file__).parent / "fake_dbt.py").read_text())
    dbt.chmod(0o755)
    supported = tmp_path / "supported.txt"
    supported.write_text("1.5.6\n")
    versions._cache.clear()
    worker_settings = replace(
        settings,
        secrets_private_key=keys.private,
        artifacts_dir=tmp_path / "artifacts",
        work_dir=tmp_path / "work",
        dbt_dir=tmp_path / "dbt",
        duckdb_version_url=supported.as_uri(),
    )
    sql.execute("update instance set repo_url = %s, dbt_project_dir = 'transform'", (repo.as_uri(),))
    w = Worker(worker_settings, name="test-worker", release_lookup=lambda url, pre: "v1.0.0")
    w.heartbeat_seconds = 0.2
    return w


def make_env(sql, keys, slug="prod", **overrides) -> int:
    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('t', %s, '') returning id",
        (sealing.seal(keys.public, TOKEN),),
    ).fetchone()["id"]
    values = {
        "slug": slug,
        "name": slug.title(),
        "service_account": f"{slug}_sa",
        "token_secret_id": secret,
        "ref_kind": "branch",
        "ref_name": "main",
        "target_database": f"analytics_{slug}",
        "dbt_target": slug,
        "dbt_version": "2.0.0",
        "duckdb_version": "1.5.6",
        **overrides,
    }
    env_id = sql.execute(
        f"insert into environments ({', '.join(values)})"
        f" values ({', '.join(['%s'] * len(values))}) returning id",
        list(values.values()),
    ).fetchone()["id"]
    sql.execute(
        "insert into environment_attachments (environment_id, alias, source) values"
        " (%s, 'ingest', 'md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11')",
        (env_id,),
    )
    return env_id


def make_job(sql, env_id, **overrides) -> int:
    values = {"environment_id": env_id, "name": "Nightly", "command": "build", **overrides}
    return sql.execute(
        f"insert into jobs ({', '.join(values)}) values ({', '.join(['%s'] * len(values))}) returning id",
        list(values.values()),
    ).fetchone()["id"]


def run_row(sql, run_id):
    return sql.execute("select *, status::text as status from runs where id = %s", (run_id,)).fetchone()


def log_text(sql, run_id) -> str:
    return "\n".join(
        r["line"] for r in sql.execute("select line from run_logs where run_id = %s order by seq", (run_id,))
    )


def test_successful_build(worker, sql, keys, repo):
    env_id = make_env(sql, keys)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, select_spec="tag:daily"), "manual")
    assert worker.run_once()

    run = run_row(sql, run_id)
    assert run["status"] == "success", log_text(sql, run_id)
    assert run["git_sha"] == git(repo, "rev-parse", "HEAD") and run["git_ref"] == "main"

    log = log_text(sql, run_id)
    assert "build --project-dir" in log and "--target prod --select tag:daily" in log
    # The token reaches dbt as an environment variable but is masked in the log and absent from the profile.
    assert "token: ****" in log and TOKEN not in log
    assert "md:analytics_prod" in log and "alias: ingest" in log and "read_only: true" in log
    env_keys = next(line for line in log.splitlines() if line.startswith("env keys:"))
    assert "MOTHERDUCK_TOKEN" in env_keys and "CONDUCKTOR" not in env_keys

    kept = worker.settings.artifacts_dir / "runs" / str(run_id)
    assert (kept / "manifest.json").is_file() and (kept / "metadata" / "nodes.parquet").is_file()
    nodes = sql.execute(
        "select unique_id, status from run_nodes where run_id = %s order by unique_id", (run_id,)
    ).fetchall()
    assert [n["status"] for n in nodes] == ["success", "pass"]
    assert sql.execute("select run_id from environment_state").fetchone()["run_id"] == run_id
    assert not (worker.settings.work_dir / "runs" / str(run_id)).exists()


def test_defer_uses_latest_successful_run(worker, sql, keys):
    env_id = make_env(sql, keys)
    ci_id = make_env(sql, keys, slug="ci")
    first = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    second = runs.enqueue_job(
        sql, make_job(sql, ci_id, name="CI", select_spec="state:modified+", defer_environment_id=env_id), "ci"
    )
    worker.run_once()

    run = run_row(sql, second)
    assert run["status"] == "success" and run["defer_run_id"] == first
    assert f"--state {worker.settings.artifacts_dir / 'runs' / str(first)} --defer" in log_text(sql, second)


def test_defer_without_state_runs_without_it(worker, sql, keys):
    env_id = make_env(sql, keys)
    ci_id = make_env(sql, keys, slug="ci")
    run_id = runs.enqueue_job(sql, make_job(sql, ci_id, defer_environment_id=env_id), "ci")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert "has no successful run to defer to yet" in log_text(sql, run_id)


def test_duckdb_version_mismatch_refuses_to_start(worker, sql, keys):
    env_id = make_env(sql, keys, duckdb_version="1.4.0")
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "error" and "MotherDuck supports 1.5.6" in run["error"]
    assert "fake dbt" not in log_text(sql, run_id)


def test_parse_needs_no_token(worker, sql, keys):
    env_id = make_env(sql, keys, token_secret_id=None, duckdb_version=None)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id, command="parse"), "git")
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

    assert worker.claim(sql)["id"] == a
    # b waits for a; c is in another environment, so it can start.
    assert worker.claim(sql)["id"] == c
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
