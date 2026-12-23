"""Updates: the updater follows its image's tag, installs new images, and puts the old one back when one fails."""

import os
import re
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from duckbuild import db, runs, updater, updates
from tests.test_worker import make_env, make_job

IMAGE = "ghcr.io/acme/duckbuild:main"
OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
PROJECT = "duckbuild"
WORKDIR = "/home/deploy/duckbuild"
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
# The page's source fields, left as they are.
KEEP = {"track": "stable", "dbt_channel": "stable", "dbt_mode": "notify"}


class FakeDocker(updater.Docker):
    """The host's Docker: the updater's container, the web app, Postgres, images and helper containers."""

    def __init__(self):
        self.images = {
            OLD: self._image(OLD, "main", "1111111aaaa"),
            NEW: self._image(NEW, "main", "2222222bbbb"),
        }
        self.tags = {IMAGE: OLD}
        self.registry = NEW  # What the tag points to in the registry.
        self.pull_error: str | None = None
        self.running = OLD
        self.web_health = "healthy"
        self.helpers: dict[str, dict] = {}
        self.started: list[tuple[str, str, list[str]]] = []
        self.pruned = False
        self.migrations = {"default": [f.name for f in db._migration_files()]}

    @staticmethod
    def _image(image_id, version, revision, digests=True):
        return {
            "Id": image_id,
            "RepoDigests": [f"ghcr.io/acme/duckbuild@sha256:{image_id[-8:]}"] if digests else [],
            "Config": {
                "Labels": {
                    "org.opencontainers.image.version": version,
                    "org.opencontainers.image.revision": revision,
                }
            },
        }

    def replace(self, image_id: str) -> None:
        """What the helper's `docker compose up -d` does: every service on the tag's image."""
        self.running = image_id

    def inspect(self, ref):
        if ref == "me":
            return {
                "Image": self.running,
                "Config": {
                    "Image": IMAGE,
                    "Labels": {
                        "com.docker.compose.project": PROJECT,
                        "com.docker.compose.project.working_dir": WORKDIR,
                        "com.docker.compose.project.config_files": f"{WORKDIR}/compose.yaml",
                    },
                },
            }
        return self.helpers.get(ref)

    def image(self, ref):
        return self.images.get(self.tags.get(ref, ref))

    def login(self, registry, user, token):
        pass

    def pull(self, ref):
        if self.pull_error:
            raise updater.DockerError(self.pull_error)
        self.tags[ref] = self.registry

    def tag(self, image_id, ref):
        self.tags[ref] = image_id

    def service(self, project, service):
        assert service == "web"
        return {"Image": self.running, "State": {"Running": True, "Health": {"Status": self.web_health}}}

    def start_helper(self, name, image_id, workdir, command):
        self.started.append((name, image_id, command))
        self.helpers[name] = {"State": {"Running": True, "ExitCode": 0}}

    def logs(self, name):
        return "pg_dump: error: connection refused"

    def remove(self, name):
        self.helpers.pop(name, None)

    def list_dir(self, ref, path):
        assert path == updater.MIGRATIONS
        return self.migrations.get(self.tags.get(ref, ref), self.migrations["default"])

    def prune_images(self):
        self.pruned = True


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def up(settings, docker):
    return updater.Updater(settings, docker=docker, hostname="me")


def instance(sql):
    return sql.execute("select * from instance").fetchone()


def latest(sql):
    return sql.execute("select * from updates order by id desc limit 1").fetchone()


def set_mode(sql, mode, start=None, end=None, timezone="UTC"):
    sql.execute(
        "update instance set update_mode = %s, update_window_start = %s, update_window_end = %s, update_timezone = %s",
        (mode, start, end, timezone),
    )


def test_it_reports_what_it_runs_and_what_the_tag_points_to(up, sql, docker):
    up.tick(NOON)
    i = instance(sql)
    assert i["update_image"] == IMAGE
    assert i["update_running_version"] == "main · 1111111"
    assert i["update_available_id"] == NEW
    assert i["update_available_version"] == "main · 2222222"
    assert i["update_check_error"] is None
    assert updates.available(i)


def test_notify_mode_alerts_once_per_image(up, sql, admin):
    up.tick(NOON)
    up.tick(NOON + timedelta(minutes=10))
    alerts = sql.execute("select kind, subject from alerts").fetchall()
    assert [(a["kind"], a["subject"]) for a in alerts] == [
        ("update", "[Duckbuild] Update available: main · 2222222")
    ]
    assert sql.execute("select email from alert_deliveries").fetchone()["email"] == "ada@example.com"
    assert latest(sql) is None  # Told, not installed.


def test_alerts_go_to_the_admins_picked(app, admin, up, sql):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    make_viewer(app, browser, "admin")
    operator = make_viewer(app, browser, "operator")
    ids = {r["role"]: r["id"] for r in sql.execute("select id, role::text from users order by id desc")}
    ada = sql.execute("select id from users where email = 'ada@example.com'").fetchone()["id"]
    other = sql.execute("select id, email from users where role = 'admin' and id <> %s", (ada,)).fetchone()
    # It starts with whoever set up the instance; another admin isn't added.
    assert updates.recipients(sql) == ["ada@example.com"]
    page = browser.get("/admin/updates").text
    assert f'<option value="{other["id"]}">' in page
    assert f'<option value="{ids["operator"]}">' not in page  # Only admins can be picked.

    add = lambda who, user: who.post(  # noqa: E731
        "/admin/updates/recipients", data={"user_id": user}, follow_redirects=False
    )
    assert add(browser, ids["operator"]).status_code == 404
    assert add(operator, other["id"]).status_code == 403
    assert add(browser, other["id"]).headers["location"] == "/admin/updates#notifications"
    assert "Add a Recipient" not in browser.get("/admin/updates").text  # Everyone is on it.
    assert operator.post(f"/admin/updates/recipients/{ada}/delete").status_code == 403
    browser.post(f"/admin/updates/recipients/{ada}/delete")
    up.tick(NOON)
    assert [r["email"] for r in sql.execute("select email from alert_deliveries")] == [other["email"]]

    # Someone who's no longer an active admin stops getting them.
    sql.execute("update users set role = 'operator' where id = %s", (other["id"],))
    assert updates.recipients(sql) == []


def test_sending_alerts_cant_be_saved_without_recipients(admin, sql):
    browser, _ = admin
    sql.execute("update users set update_alerts = false")
    auto = {"dbt_channel": "stable", "dbt_mode": "auto", "track": "main", "mode": "auto", "timezone": "UTC"}
    for field in ("mode", "dbt_mode"):
        refused = browser.post("/admin/updates", data={**auto, field: "notify"})
        assert refused.status_code == 422
        texts = re.findall(r'data-needs-recipients="notify" (hidden)?', refused.text)
        assert texts == (["", "hidden"] if field == "mode" else ["hidden", ""])
    assert updates.track(instance(sql)) == "stable"  # Nothing was saved.
    assert browser.post("/admin/updates", data=auto).status_code == 200
    ada = sql.execute("select id from users where email = 'ada@example.com'").fetchone()["id"]
    browser.post("/admin/updates/recipients", data={"user_id": ada})
    assert browser.post("/admin/updates", data={**auto, "mode": "notify"}).status_code == 200


def test_no_alert_without_recipients(up, sql, admin):
    sql.execute("update users set update_alerts = false")
    up.tick(NOON)
    assert updates.available(instance(sql))
    assert sql.execute("select count(*) as n from alerts").fetchone()["n"] == 0


def test_an_older_instance_starts_with_its_first_active_admin(sql):
    """Migration 0114's own update, on a database that had people before it."""
    migration = next(f for f in db._migration_files() if f.name.startswith("0114"))
    for email, role, disabled in (
        ("gone@example.com", "admin", True),
        ("viewer@example.com", "viewer", False),
        ("First@example.com", "admin", False),
        ("second@example.com", "admin", False),
    ):
        sql.execute(
            "insert into users (email, display_name, role, webauthn_id, disabled_at)"
            " values (%s, 'X', %s, %s, case when %s then now() end)",
            (email, role, os.urandom(16), disabled),
        )
    sql.execute("update users " + migration.read_text().split("update users ")[1])
    assert updates.recipients(sql) == ["first@example.com"]


def test_checks_wait_five_minutes_unless_asked(up, sql, docker):
    up.tick(NOON)
    docker.registry = OLD
    up.tick(NOON + timedelta(minutes=1))
    assert instance(sql)["update_available_id"] == NEW
    updates.request_check(sql)
    up.tick(NOON + timedelta(minutes=2))
    assert instance(sql)["update_available_id"] == OLD
    assert instance(sql)["update_check_requested_at"] is None


def test_off_never_checks_on_its_own(up, sql, docker):
    set_mode(sql, "off")
    up.tick(NOON)
    assert instance(sql)["update_checked_at"] is None


def test_a_failed_pull_is_shown(up, sql, docker):
    docker.pull_error = "unauthorized"
    up.tick(NOON)
    assert instance(sql)["update_check_error"] == f"Couldn't pull {IMAGE}: unauthorized"


def test_a_local_build_has_nothing_to_check(up, sql, docker):
    docker.images[OLD] = docker._image(OLD, "", "", digests=False)
    up.tick(NOON)
    assert "was built on this host" in instance(sql)["update_check_error"]
    assert not updates.available(instance(sql))


def test_an_automatic_update_installs_and_finishes_after_the_restart(up, sql, docker):
    set_mode(sql, "auto")
    up.tick(NOON)
    u = latest(sql)
    assert u["status"] == "installing"
    assert (u["from_version"], u["to_version"]) == ("main · 1111111", "main · 2222222")
    assert u["backup"].startswith("backups/duckbuild-")
    assert u["migrations"] > 40
    # The helper runs from the updater's own image, beside .env.
    name, image_id, command = docker.started[0]
    assert (name, image_id) == (f"{PROJECT}-update-{u['id']}", OLD)
    assert command == [
        "duckbuild", "install-update", "--image", IMAGE, "--project", PROJECT,
        "--file", f"{WORKDIR}/compose.yaml", "--backup", u["backup"],
    ]  # fmt: skip
    assert instance(sql)["runs_paused_at"] is not None

    docker.replace(NEW)
    docker.web_health = "starting"
    up.tick(NOON + timedelta(minutes=1))
    assert latest(sql)["status"] == "installing"
    docker.web_health = "healthy"
    up.tick(NOON + timedelta(minutes=2))
    u = latest(sql)
    assert u["status"] == "done" and u["finished_at"] is not None
    assert instance(sql)["runs_paused_at"] is None
    assert instance(sql)["update_running_version"] == "main · 2222222"
    assert not updates.available(instance(sql))
    assert docker.pruned and not docker.helpers


def test_an_update_waits_for_running_runs_and_holds_new_ones(up, sql, docker, keys, worker):
    env = make_env(sql, keys)
    running = runs.enqueue_job(sql, make_job(sql, env), "manual")
    assert worker.claim(sql)[1]["id"] == running
    set_mode(sql, "auto")
    up.tick(NOON)
    assert latest(sql)["status"] == "waiting"
    assert not docker.started

    queued = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, slug="staging")), "manual")
    assert worker.claim(sql) is None  # Held while the update waits.
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (running,))
    up.tick(NOON + timedelta(minutes=1))
    assert latest(sql)["status"] == "installing"
    docker.replace(NEW)
    up.tick(NOON + timedelta(minutes=2))
    assert worker.claim(sql)[1]["id"] == queued


def test_a_waiting_update_can_be_cancelled(up, sql, docker, keys, worker):
    env = make_env(sql, keys)
    runs.enqueue_job(sql, make_job(sql, env), "manual")
    worker.claim(sql)
    updates.request_check(sql)
    up.tick(NOON)
    updates.request_install(sql, None)
    up.tick(NOON)
    assert latest(sql)["status"] == "waiting"
    assert updates.cancel(sql)
    assert latest(sql)["status"] == "cancelled"
    assert instance(sql)["runs_paused_at"] is None


def test_get_updates_checks_for_a_new_version(app, admin, sql, up, docker, monkeypatch):
    from duckbuild.api import tools
    from tests.test_api import agent, call, make_token

    browser, _ = admin
    reader = agent(app, make_token(browser, label="Reader"))
    docker.registry = OLD
    up.tick(NOON)
    # A version published since the updater's last check: while get_updates waits, the updater answers its request.
    docker.registry = NEW
    ticks: list[datetime] = []
    monkeypatch.setattr(
        tools.time, "sleep", lambda _: ticks.append(NOON) or up.tick(NOON + timedelta(seconds=15))
    )
    state = call(reader, "get_updates").json()
    assert (state["available_version"], state["status"]) == ("main · 2222222", "idle") and len(ticks) == 1
    # A check in the last minute is answer enough, so polling doesn't ask again. (The test's updater keeps fake time.)
    sql.execute("update instance set update_checked_at = now()")
    assert call(reader, "get_updates").json()["status"] == "idle" and len(ticks) == 1

    # When the updater doesn't answer in time, it says it's still checking.
    sql.execute("update instance set update_checked_at = now() - interval '5 minutes'")
    monkeypatch.setattr(tools, "CHECK_WAIT", 0.0)
    assert call(reader, "get_updates").json()["status"] == "checking"


def test_an_admin_token_installs_an_update_and_follows_it(app, admin, sql, up, docker, monkeypatch):
    from duckbuild.api import tools
    from tests.test_api import agent, call, make_token

    # The updater is driven by hand here, so get_updates doesn't ask it to check.
    monkeypatch.setattr(tools, "_check_now", lambda call: None)
    browser, _ = admin
    client = agent(app, make_token(browser, scope="admin"))
    reader = agent(app, make_token(browser, label="Reader"))
    assert call(client, "install_update").status_code == 503  # No updater has reported.

    docker.registry = OLD
    up.tick(NOON)
    assert call(reader, "get_version").json() == {"version": "main · 1111111"}
    state = call(reader, "get_updates").json()
    assert (state["running_version"], state["available_version"]) == ("main · 1111111", None)
    assert state["status"] == "idle" and state["last_update"] is None

    # With nothing new, the check finds that out and the request ends there.
    assert call(client, "install_update").status_code == 200
    assert call(reader, "get_updates").json()["status"] == "checking"
    up.tick(NOON)
    assert call(reader, "get_updates").json()["status"] == "idle"
    assert latest(sql) is None

    # A version pushed since the last check is found and installed without waiting for the next one.
    docker.registry = NEW
    assert call(reader, "install_update").status_code == 403
    assert call(client, "install_update").status_code == 200
    up.tick(NOON)
    state = call(reader, "get_updates").json()
    assert (state["status"], state["available_version"]) == ("installing", "main · 2222222")
    assert call(client, "install_update").status_code == 409
    docker.replace(NEW)
    up.tick(NOON + timedelta(minutes=1))
    up.tick(NOON + timedelta(minutes=2))  # The new version looks for a newer one first.
    state = call(reader, "get_updates").json()
    assert (state["running_version"], state["status"]) == ("main · 2222222", "idle")
    assert state["last_update"]["status"] == "done" and state["last_update"]["requested_by"]
    logged = sql.execute("select detail from audit_log where action = 'instance.update.install'").fetchall()
    assert len(logged) == 2 and all(r["detail"]["tool"] == "install_update" for r in logged)

    # The updates it makes reach every project, so a token limited to some can't start one.
    project = sql.execute("select id from projects").fetchone()["id"]
    page = browser.post(
        "/account/tokens",
        data={
            "label": "Main",
            "control_scope": "admin",
            "expires": "30",
            "reach": "some",
            "projects": [project],
        },
    )
    limited = agent(app, re.search(r'value="(duckbuild_[^"]+)"', page.text).group(1))
    assert call(limited, "install_update").status_code == 403


def test_automatic_updates_wait_for_the_window(up, sql, docker):
    set_mode(sql, "auto", time(2), time(4), "America/Chicago")
    up.tick(NOON)
    assert latest(sql) is None
    up.tick(datetime(2026, 12, 2, 8, 30, tzinfo=UTC))  # 02:30 in Chicago.
    assert latest(sql)["status"] == "installing"


def test_the_window_can_cross_midnight():
    w = updates.Window(time(22), time(4), "UTC")
    assert w.contains(datetime(2026, 12, 1, 23, tzinfo=UTC))
    assert w.contains(datetime(2026, 12, 1, 3, tzinfo=UTC))
    assert not w.contains(datetime(2026, 12, 1, 12, tzinfo=UTC))
    assert updates.Window(None, None, "UTC").contains(NOON)


def test_an_unhealthy_update_goes_back_to_the_old_image(up, sql, docker, admin):
    set_mode(sql, "auto")
    up.tick(NOON)
    docker.replace(NEW)
    docker.web_health = "unhealthy"
    up.tick(NOON + timedelta(minutes=1))
    assert latest(sql)["status"] == "installing"
    up.tick(NOON + timedelta(minutes=6))
    u = latest(sql)
    assert u["status"] == "rolling_back"
    assert docker.tags[IMAGE] == OLD  # The tag points back at the old image, which the helper starts.
    name, image_id, command = docker.started[-1]
    assert (name, image_id) == (f"{PROJECT}-update-{u['id']}-rollback", NEW)
    assert "--backup" not in command

    docker.replace(OLD)
    docker.web_health = "healthy"
    up.tick(NOON + timedelta(minutes=7))
    u = latest(sql)
    assert u["status"] == "rolled_back"
    assert u["error"] == "The web app wasn't healthy five minutes after the update."
    assert instance(sql)["runs_paused_at"] is None
    assert (
        "Update to main · 2222222 rolled back"
        in sql.execute("select subject from alerts order by id desc").fetchone()["subject"]
    )

    # It doesn't try the same image again on its own, but an admin can.
    docker.tags[IMAGE] = NEW
    up.tick(NOON + timedelta(minutes=20))
    assert latest(sql)["id"] == u["id"]
    updates.request_install(sql, None)
    up.tick(NOON + timedelta(minutes=21))
    assert latest(sql)["status"] == "installing"


def test_no_rollback_once_the_database_is_migrated(up, sql, docker):
    set_mode(sql, "auto")
    up.tick(NOON)
    docker.replace(NEW)
    docker.web_health = "unhealthy"
    sql.execute("insert into schema_migrations (name) values ('9999_newer.sql')")
    up.tick(NOON + timedelta(minutes=6))
    u = latest(sql)
    assert u["status"] == "failed"
    assert f"restore {u['backup']}" in u["error"]
    assert docker.tags[IMAGE] == NEW


def test_a_helper_that_fails_before_replacing_anything(up, sql, docker):
    set_mode(sql, "auto")
    up.tick(NOON)
    name = docker.started[0][0]
    docker.helpers[name] = {"State": {"Running": False, "ExitCode": 1}}
    up.tick(NOON + timedelta(minutes=1))
    u = latest(sql)
    assert u["status"] == "failed"
    assert "pg_dump: error" in u["error"]
    assert name not in docker.helpers


# The helper


class HelperDocker(updater.Docker):
    def __init__(self, files):
        self.files = files
        self.calls = []

    def service(self, project, service):
        return {"Id": "pg"}

    def dump(self, container_id, path):
        path.write_bytes(b"PGDMP")
        self.calls.append(("dump", path.name))

    def read_file(self, ref, path):
        return self.files.get(path)

    def compose_up(self, project, files):
        self.calls.append(("up", project, files))


def test_the_helper_backs_up_copies_the_deploy_files_and_starts_the_services(tmp_path: Path):
    (tmp_path / "compose.yaml").write_text("old")
    (tmp_path / "Caddyfile").write_text("same")
    backups = tmp_path / "backups"
    backups.mkdir()
    for n in range(6):
        (backups / f"duckbuild-2026010{n}-000000.dump").write_bytes(b"")
    docker = HelperDocker({"/app/deploy/compose.yaml": "new", "/app/deploy/Caddyfile": "same"})
    compose = str(tmp_path / "compose.yaml")
    updater.install(
        docker,
        image=IMAGE,
        project=PROJECT,
        workdir=tmp_path,
        files=[compose],
        backup="backups/duckbuild-20261201-120000.dump",
    )
    assert (tmp_path / "compose.yaml").read_text() == "new"
    assert sorted(p.name for p in backups.iterdir()) == [
        "duckbuild-20260102-000000.dump",
        "duckbuild-20260103-000000.dump",
        "duckbuild-20260104-000000.dump",
        "duckbuild-20260105-000000.dump",
        "duckbuild-20261201-120000.dump",
    ]
    assert oct((backups / "duckbuild-20261201-120000.dump").stat().st_mode & 0o777) == "0o600"
    assert docker.calls[-1] == ("up", PROJECT, [compose])
    assert os.stat(tmp_path / "compose.yaml").st_uid == os.stat(tmp_path).st_uid


def test_the_helper_leaves_a_compose_file_compose_doesnt_read(tmp_path: Path):
    (tmp_path / "compose.yaml").write_text("old")
    docker = HelperDocker({"/app/deploy/compose.yaml": "new"})
    updater.install(
        docker,
        image=IMAGE,
        project=PROJECT,
        workdir=tmp_path,
        files=[str(tmp_path / "custom.yaml")],
        backup=None,
    )
    assert (tmp_path / "compose.yaml").read_text() == "old"


def test_registry_names():
    assert updater.registry_of("ghcr.io/acme/duckbuild:main") == "ghcr.io"
    assert updater.registry_of("acme/duckbuild:main") == "docker.io"
    assert updater.registry_of("localhost:5000/duckbuild") == "localhost:5000"


# The page


def test_the_updates_page_saves_the_mode_and_window(admin, sql):
    browser, _ = admin
    page = browser.get("/admin/updates")
    assert page.status_code == 200
    assert "Not Running" in page.text
    response = browser.post(
        "/admin/updates",
        data={
            **KEEP,
            "mode": "auto",
            "window_start": "02:00",
            "window_end": "04:00",
            "timezone": "Europe/Berlin",
        },
    )
    assert response.status_code == 200
    i = instance(sql)
    assert (i["update_mode"], i["update_window_start"], i["update_window_end"], i["update_timezone"]) == (
        "auto", time(2), time(4), "Europe/Berlin",
    )  # fmt: skip
    bad = browser.post(
        "/admin/updates", data={**KEEP, "mode": "auto", "window_start": "02:00", "timezone": "UTC"}
    )
    assert bad.status_code == 422
    assert "Set both times, or neither." in bad.text


def test_the_updates_page_shows_an_available_update_and_starts_it(admin, sql, up, docker):
    browser, _ = admin
    up.tick(NOON)
    page = browser.get("/admin/updates").text
    assert "Install main · <code>2222222</code>" in page
    assert "Duckbuild main · <code>1111111</code>" in page and "Duckbuild main · <code>2222222</code>" in page
    browser.post("/admin/updates/install")
    assert instance(sql)["update_install_requested_at"] is not None
    up.tick(NOON)
    u = latest(sql)
    assert u["status"] == "installing"
    assert u["requested_by"] is not None
    assert "Installing main · <code>2222222</code>" in browser.get("/admin/updates").text


def test_the_page_follows_a_check_or_install_until_it_settles(admin, sql):
    browser, _ = admin
    sql.execute("update instance set dbt_version = '2.0.0'")
    polls = lambda: re.findall(r'hx-select="#([\w-]+)"', browser.get("/admin/updates").text)  # noqa: E731
    assert polls() == []
    browser.post("/admin/updates/check")
    browser.post("/admin/updates/dbt/check")
    assert polls() == ["version-status", "dbt-status", "history"]
    sql.execute("update instance set update_check_requested_at = null, dbt_check_requested_at = null")
    assert polls() == []
    sql.execute("update instance set dbt_install_requested_at = now()")
    assert polls() == ["dbt-status"]


def test_a_poll_leaves_the_settings_alone(admin, sql):
    """Settings sit beside the status that polls, not in it, so a poll never undoes a change not saved yet."""
    browser, _ = admin
    browser.post("/admin/updates/check-all")
    page = browser.get("/admin/updates").text
    for status, setting in (("version-status", "track"), ("dbt-status", "dbt_channel")):
        polled = page.split(f'<div id="{status}"')[1].split('<div class="update-settings">')[0]
        assert polled.count("<div") + 1 == polled.count("</div>")
        assert f'<select id="{setting}"' in page.split(f'<div id="{status}"')[1].split("</section>")[0]


def test_the_page_reloads_once_an_update_it_follows_is_installed(admin, sql, up, docker):
    browser, _ = admin
    up.tick(NOON)
    browser.post("/admin/updates/install")
    up.tick(NOON)
    url = re.search(r'hx-get="(/admin/updates\?installing=\d+)"', browser.get("/admin/updates").text)[1]
    poll = lambda: browser.get(url, headers={"HX-Request": "true"})  # noqa: E731
    assert "HX-Refresh" not in poll().headers
    sql.execute("update updates set status = 'done', finished_at = now()")
    assert poll().headers["HX-Refresh"] == "true"
    assert "<h2>Version</h2>" in browser.get(url).text  # Opened as a page, it's just the page


def test_the_window_is_only_for_automatic_updates(admin, sql):
    browser, _ = admin
    sql.execute("update instance set dbt_mode = 'notify'")
    page = browser.get("/admin/updates").text
    when = 'data-enabled-when="mode:auto|dbt_mode:auto"'
    assert f'id="window_start" name="window_start" type="time" value="" {when} disabled' in page
    browser.post(
        "/admin/updates",
        data={**KEEP, "mode": "auto", "window_start": "00:00", "window_end": "02:00", "timezone": "UTC"},
    )
    assert f'value="00:00" {when}>' in browser.get("/admin/updates").text
    # Another mode sends no window, and the one set is kept for when automatic updates are back on.
    browser.post("/admin/updates", data={**KEEP, "mode": "notify"})
    i = instance(sql)
    assert (i["update_mode"], i["update_window_start"], i["update_window_end"]) == (
        "notify",
        time(0),
        time(2),
    )


# Repository and track


def test_the_first_run_follows_what_the_services_were_started_on(up, sql):
    up.tick(NOON)
    i = instance(sql)
    assert (i["update_track"], i["update_target"]) == ("main", IMAGE)


def test_it_follows_the_repository_its_image_was_published_to(up, sql, docker):
    """A fork's image names the fork, whatever .env called it."""
    docker.images[OLD]["Config"]["Labels"][updater.REPOSITORY_LABEL] = "ghcr.io/fork/duckbuild"
    up.tick(NOON)
    assert instance(sql)["update_target"] == "ghcr.io/fork/duckbuild:main"


def test_changing_the_track_on_the_page_checks_the_new_one(admin, sql):
    browser, _ = admin
    browser.post("/admin/updates", data={**KEEP, "track": "main", "mode": "notify"})
    i = instance(sql)
    assert i["update_track"] == "main"
    assert i["update_check_requested_at"] is not None


def test_a_version_tag_follows_releases(settings, docker, sql):
    docker.tags = {"ghcr.io/acme/duckbuild:1.2.0": OLD}
    up = updater.Updater(settings, docker=docker, hostname="me")
    up.me = lambda: updater.Me("ghcr.io/acme/duckbuild:1.2.0", OLD, PROJECT, WORKDIR, [])
    up.tick(NOON)
    assert instance(sql)["update_track"] == "stable"


def test_changing_the_track_checks_it_and_installs_it_with_env_kept_in_step(up, sql, docker):
    up.tick(NOON)
    docker.registry = OLD  # :main is what runs.
    sql.execute("update instance set update_track = 'stable', update_check_requested_at = now()")
    docker.tags["ghcr.io/acme/duckbuild:stable"] = None
    docker.registry = NEW
    up.tick(NOON + timedelta(minutes=1))
    i = instance(sql)
    assert i["update_target"] == "ghcr.io/acme/duckbuild:stable"
    assert i["update_available_id"] == NEW
    set_mode(sql, "auto")
    up.tick(NOON + timedelta(minutes=2))
    u = latest(sql)
    assert (u["image"], u["from_image"]) == ("ghcr.io/acme/duckbuild:stable", IMAGE)
    assert docker.started[-1][2][:4] == [
        "duckbuild",
        "install-update",
        "--image",
        "ghcr.io/acme/duckbuild:stable",
    ]


def test_stable_built_from_main_is_noted(up, sql, docker):
    up.tick(NOON)
    sql.execute("update instance set update_track = 'stable', update_check_requested_at = now()")
    up.tick(NOON + timedelta(minutes=1))
    assert instance(sql)["update_stable_is_main"]


def test_an_image_behind_the_database_is_never_installed(up, sql, docker, admin):
    docker.migrations[NEW] = [f.name for f in db._migration_files()][:-1]
    set_mode(sql, "auto")
    up.tick(NOON)
    i = instance(sql)
    assert "behind the database" in i["update_blocked"]
    assert "(1 migration it doesn't know)" in i["update_blocked"]
    assert latest(sql) is None
    updates.request_install(sql, None)
    up.tick(NOON + timedelta(minutes=1))
    assert latest(sql) is None
    assert instance(sql)["update_install_requested_at"] is None
    browser, _ = admin
    page = browser.get("/admin/updates").text
    assert "behind the database" in page and "Install main" not in page


def test_an_image_knows_the_migrations_it_renamed(up, sql, docker):
    # The database ran one under the name it was first published with, which the image keeps a file for.
    docker.migrations[NEW] = [f.name for f in db._sql_files()]
    sql.execute(
        "update schema_migrations set name = '0063_api_rate_limit.sql' where name = '0111_api_rate_limit.sql'"
    )
    up.tick(NOON)
    assert instance(sql)["update_available_id"] == NEW and instance(sql)["update_blocked"] is None


def test_the_helper_points_env_at_the_image(tmp_path: Path):
    (tmp_path / ".env").write_text(
        "DOMAIN=x\nDUCKBUILD_IMAGE=ghcr.io/acme/duckbuild:main\nPOSTGRES_PASSWORD=p\n"
    )
    (tmp_path / ".env").chmod(0o640)
    updater.install(
        HelperDocker({}),
        image="ghcr.io/acme/duckbuild:stable",
        project=PROJECT,
        workdir=tmp_path,
        files=[],
        backup=None,
    )
    assert (tmp_path / ".env").read_text() == (
        "DOMAIN=x\nDUCKBUILD_IMAGE=ghcr.io/acme/duckbuild:stable\nPOSTGRES_PASSWORD=p\n"
    )
    assert oct((tmp_path / ".env").stat().st_mode & 0o777) == "0o640"
    (tmp_path / ".env").write_text("DOMAIN=x")
    updater.install(HelperDocker({}), image=IMAGE, project=PROJECT, workdir=tmp_path, files=[], backup=None)
    assert (tmp_path / ".env").read_text() == f"DOMAIN=x\nDUCKBUILD_IMAGE={IMAGE}\n"


def test_image_names_split_into_repository_and_tag():
    assert updates.split_image("ghcr.io/acme/duckbuild:main") == ("ghcr.io/acme/duckbuild", "main")
    assert updates.split_image("localhost:5000/duckbuild") == ("localhost:5000/duckbuild", "latest")
    assert updates.split_image("localhost:5000/duckbuild:1.2") == ("localhost:5000/duckbuild", "1.2")


def test_dbt_settings_save_with_the_rest(admin, sql):
    browser, _ = admin
    browser.post(
        "/admin/updates", data={**KEEP, "mode": "notify", "dbt_channel": "latest", "dbt_mode": "auto"}
    )
    i = instance(sql)
    assert (i["dbt_channel"], i["dbt_mode"]) == ("latest", "auto")
    assert i["dbt_check_requested_at"] is not None
    sql.execute(
        "update instance set dbt_version = '2.0.13', dbt_available = '2.0.14', dbt_checked_at = now()"
    )
    page = browser.get("/admin/updates").text
    assert "dbt 2.0.13" in page and "Install dbt 2.0.14" in page


def test_a_pulled_image_without_registry_digests_still_counts_as_published(up, sql, docker):
    """Docker's containerd image store can report no digests for a pulled image; its label says where it's from."""
    docker.images[OLD] = docker._image(OLD, "main", "1111111", digests=False)
    docker.images[OLD]["Config"]["Labels"][updater.REPOSITORY_LABEL] = "ghcr.io/acme/duckbuild"
    up.tick(NOON)
    assert instance(sql)["update_check_error"] is None
    assert updates.available(instance(sql))


def test_a_new_running_image_is_checked_straight_away(up, sql, docker):
    up.tick(NOON)
    sql.execute("update instance set update_check_error = 'stale'")
    docker.replace(NEW)
    up.tick(NOON + timedelta(minutes=1))
    assert instance(sql)["update_check_error"] is None
    assert instance(sql)["update_checked_at"] == NOON + timedelta(minutes=1)
