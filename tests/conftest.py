import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from pytest_postgresql import factories

from duckbuild import db, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings
from duckbuild.web.app import create_app
from duckbuild.worker import versions
from duckbuild.worker.main import Worker
from tests.authenticator import Authenticator

postgresql_proc = factories.postgresql_proc()
postgresql = factories.postgresql("postgresql_proc")

ORIGIN = "http://testserver"
SETUP_CODE = re.compile(r"\b[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}\b")


@pytest.fixture
def database_url(postgresql) -> str:
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    db.migrate(url)
    return url


@pytest.fixture
def keys() -> sealing.KeyPair:
    return sealing.generate_keypair()


@pytest.fixture
def settings(database_url, keys) -> Settings:
    return Settings(
        database_url=database_url,
        base_url=ORIGIN,
        secrets_public_key=keys.public,
        secrets_private_key=None,
        sign_in_key=sealing.generate_key(),
    )


@pytest.fixture
def sql(database_url) -> Iterator[Conn]:
    with Conn.connect(database_url, autocommit=True, row_factory=dict_row) as conn:
        yield conn


class App:
    """A running app, its setup code, and a way to make browser-like clients."""

    def __init__(self, client: TestClient, setup_code: str | None):
        self.client = client
        self.setup_code = setup_code

    def browser(self) -> TestClient:
        c = TestClient(self.client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        return c

    def register(self, browser: TestClient, options_url: str, form: dict, authenticator: Authenticator):
        options = browser.post(options_url, data=form)
        assert options.status_code == 200, options.text
        return browser.post("/passkeys/register", json=authenticator.create(options.json()))

    def sign_in(self, browser: TestClient, authenticator: Authenticator):
        options = browser.post("/passkeys/login/options")
        return browser.post("/passkeys/login", json=authenticator.get(options.json()))


@pytest.fixture
def app(settings, caplog) -> Iterator[App]:
    caplog.set_level(logging.WARNING, logger="duckbuild.web.app")
    with TestClient(create_app(settings), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        match = SETUP_CODE.search(caplog.text)
        yield App(client, match.group(0) if match else None)


@pytest.fixture
def admin(app) -> tuple[TestClient, Authenticator]:
    """A browser signed in as the first admin, set up through the real setup flow."""
    browser, authenticator = app.browser(), Authenticator(ORIGIN)
    response = app.register(
        browser,
        "/setup/options",
        {"code": app.setup_code, "email": "ada@example.com", "display_name": "Ada"},
        authenticator,
    )
    assert response.status_code == 200, response.text
    # A project and a connection for environments to use: the connection is number 1.
    browser.post(
        "/admin/projects",
        data={
            "name": "Main",
            "slug": "main",
            "repo_url": "https://example.com/a.git",
            "dbt_project_dir": ".",
        },
    )
    browser.post(
        "/admin/connections",
        data={"name": "Prod writer", "username": "prod_sa", "token": "md_secret_token_abcd"},
    )
    return browser, authenticator


# The worker, against a local git repository and a fake dbt binary.

GIT = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo: Path, *args: str) -> str:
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


def install_dbt(dbt_dir: Path, version: str, duckdb: str) -> Path:
    """Install the fake dbt as <dbt_dir>/<version>/dbt, bundling the given DuckDB version."""
    dbt = dbt_dir / version / "dbt"
    dbt.parent.mkdir(parents=True, exist_ok=True)
    dbt.write_text(f"#!{sys.executable}\n" + (Path(__file__).parent / "fake_dbt.py").read_text())
    dbt.chmod(0o755)
    (dbt.parent / "duckdb_version").write_text(duckdb)
    return dbt


@pytest.fixture
def worker(settings, keys, tmp_path, repo, sql) -> Worker:
    install_dbt(tmp_path / "dbt", "2.0.0", "1.5.6")
    supported = tmp_path / "supported.txt"
    supported.write_text("1.5.6\n")
    versions._cache.clear()
    versions._bundled.clear()
    worker_settings = replace(
        settings,
        secrets_private_key=keys.private,
        artifacts_dir=tmp_path / "artifacts",
        work_dir=tmp_path / "work",
        dbt_dir=tmp_path / "dbt",
        duckdb_version_url=supported.as_uri(),
        # Nothing is published here, so tests never download dbt from dbt Labs.
        dbt_cdn_url=(tmp_path / "no-cdn").as_uri(),
    )
    sql.execute(
        "insert into projects (slug, name, repo_url, dbt_project_dir) values ('main', 'Main', %s, 'transform')"
        " on conflict (slug) do update set repo_url = excluded.repo_url, dbt_project_dir = excluded.dbt_project_dir",
        (repo.as_uri(),),
    )
    # The instance's dbt, as the worker would have installed it.
    sql.execute("update instance set dbt_version = '2.0.0'")
    w = Worker(worker_settings, name="test-worker", release_lookup=lambda url, pre, token=None: "v1.0.0")
    w.flight_poll_seconds = 0.01
    w.heartbeat_seconds = 0.2
    w.prepare_account = (
        lambda token, target_database, attachments, work_dir: []
    )  # Never reach MotherDuck in tests.
    w.count_rows = lambda token, relations, work_dir: {}
    return w
