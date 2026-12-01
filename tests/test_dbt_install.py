"""dbt installs: the instance's from its release channel, pinned versions, and what a run needs."""

import io
import json
import sys
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from duckbuild import dbt_versions, runs
from duckbuild.worker import dbt_install
from tests.test_worker import log_text, make_env, make_job, run_row

NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class Cdn:
    """dbt's download server, as files: versions.json and a fake dbt per version."""

    def __init__(self, root: Path):
        self.root = root
        (root / "cli").mkdir(parents=True)
        self.channels: dict[str, str] = {}

    def publish(self, version: str, duckdb: str, **channels: bool) -> None:
        fake = (Path(__file__).parent / "fake_dbt.py").read_text()
        # The fake reads the DuckDB it bundles from a file beside it; a real binary just knows.
        script = f"#!{sys.executable}\n" + fake
        with tarfile.open(self.root / "cli" / f"fs-v{version}-{dbt_install.target()}.tar.gz", "w:gz") as tar:
            for name, data, mode in (("dbt", script, 0o755), ("duckdb_version", duckdb, 0o644)):
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data.encode()), mode
                tar.addfile(info, io.BytesIO(data.encode()))
        for channel, on in channels.items():
            if on:
                self.channels[channel] = version
        (self.root / "versions.json").write_text(
            json.dumps({c: {"tag": f"v{v}", "date": "2026-11-24"} for c, v in self.channels.items()})
        )

    @property
    def url(self) -> str:
        return self.root.as_uri()


@pytest.fixture
def cdn(tmp_path):
    return Cdn(tmp_path / "cdn")


@pytest.fixture
def installer(worker, cdn, sql, tmp_path):
    import shutil

    shutil.rmtree(worker.settings.dbt_dir)
    sql.execute("update instance set dbt_version = null")
    worker.settings = replace(worker.settings, dbt_cdn_url=cdn.url, dbt_dir=tmp_path / "installed")
    return dbt_install.Maintainer(worker)


def instance(sql):
    return sql.execute("select * from instance").fetchone()


def installed(installer):
    d = installer.dbt_dir
    return sorted(p.name for p in d.iterdir() if (p / "dbt").exists()) if d.is_dir() else []


def test_the_first_version_installs_on_its_own(installer, cdn, sql):
    cdn.publish("2.0.13", "1.5.6", stable=True, latest=True)
    sql.execute("update instance set dbt_mode = 'off'")
    installer.tick(NOON)
    i = instance(sql)
    assert (i["dbt_version"], i["dbt_available"]) == ("2.0.13", "2.0.13")
    assert installed(installer) == ["2.0.13"]
    row = sql.execute("select status, duckdb_version from dbt_installs").fetchone()
    assert (row["status"], row["duckdb_version"]) == ("installed", "1.5.6")


def test_a_new_release_installs_in_the_window_and_the_old_one_goes(installer, cdn, sql):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    installer.tick(NOON)
    cdn.publish("2.0.14", "1.5.6", stable=True)
    sql.execute("update instance set update_window_start = '02:00', update_window_end = '04:00'")
    installer.tick(NOON + timedelta(hours=2))
    assert instance(sql)["dbt_available"] == "2.0.14"
    assert instance(sql)["dbt_version"] == "2.0.13"  # Outside the window.
    installer.tick(datetime(2026, 12, 2, 2, 30, tzinfo=UTC))
    assert instance(sql)["dbt_version"] == "2.0.14"
    assert installed(installer) == ["2.0.14"]


def test_a_release_motherduck_cant_take_waits(installer, cdn, sql):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    installer.tick(NOON)
    cdn.publish("2.1.0", "1.6.0", stable=True)
    installer.tick(NOON + timedelta(hours=2))
    i = instance(sql)
    assert i["dbt_version"] == "2.0.13"
    assert "bundles DuckDB 1.6.0, newer than MotherDuck supports (1.5.6)" in i["dbt_blocked"]


def test_notify_tells_admins_once_and_an_admin_installs(installer, cdn, sql, admin):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    installer.tick(NOON)
    sql.execute("update instance set dbt_mode = 'notify'")
    cdn.publish("2.0.14", "1.5.6", stable=True)
    installer.tick(NOON + timedelta(hours=2))
    installer.tick(NOON + timedelta(hours=4))
    subjects = [r["subject"] for r in sql.execute("select subject from alerts").fetchall()]
    assert subjects == ["[Duckbuild] dbt 2.0.14 is available"]
    assert instance(sql)["dbt_version"] == "2.0.13"
    sql.execute("update instance set dbt_install_requested_at = now()")
    installer.tick(NOON + timedelta(hours=4, minutes=1))
    assert instance(sql)["dbt_version"] == "2.0.14"


def test_switching_channels_checks_the_new_one(installer, cdn, sql):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    cdn.publish("2.0.14", "1.5.6", latest=True)
    installer.tick(NOON)
    assert dbt_versions.save_settings(sql, "latest", "auto") == {}
    installer.tick(NOON + timedelta(minutes=1))
    assert instance(sql)["dbt_version"] == "2.0.14"


def test_pinned_versions_are_installed_and_kept(installer, cdn, sql, keys):
    cdn.publish("2.0.11", "1.5.6")
    cdn.publish("2.0.13", "1.5.6", stable=True)
    make_env(sql, keys, dbt_version="2.0.11")
    installer.tick(NOON)
    assert installed(installer) == ["2.0.11", "2.0.13"]
    sql.execute("update environments set dbt_version = null")
    installer.tick(NOON + timedelta(minutes=1))
    assert installed(installer) == ["2.0.13"]


def test_a_run_installs_what_it_needs_first(installer, cdn, sql, keys, worker):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, dbt_version=None)), "manual")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert "Installing dbt 2.0.13" in log_text(sql, run_id)
    assert instance(sql)["dbt_version"] == "2.0.13"


def test_a_version_that_isnt_published_fails_the_run_and_is_recorded(installer, cdn, sql, keys, worker):
    cdn.publish("2.0.13", "1.5.6", stable=True)
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, dbt_version="9.9.9")), "manual")
    worker.run_once()
    assert "Couldn't install dbt 9.9.9" in run_row(sql, run_id)["error"]
    assert (
        sql.execute("select status from dbt_installs where version = '9.9.9'").fetchone()["status"]
        == "failed"
    )
