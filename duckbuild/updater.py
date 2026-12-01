"""The updater: keeps an instance on the newest image of the repository and track it follows.

It runs as its own Compose service, the only one with the Docker socket. Every few minutes it pulls
<repository>:<track> and reports what it finds on Settings → Updates. The repository is the one the running image
says it was published to, so a fork's images follow the fork; the track is set on that page, at first taken from
the image the services were started on. When an update is due, it holds new runs, waits for running ones to finish, then starts a
helper container from its own image, outside the Compose project. The helper backs up Postgres, copies the new
image's compose.yaml and Caddyfile next to .env, points DUCKBUILD_IMAGE in .env at it, and runs
`docker compose up -d`. An image that doesn't know all of the database's migrations is never installed: older code
can't run on a database a newer version migrated.

That replaces every service, this one included, so each step is kept in the updates table and the new updater
finishes the job. It waits for the web app to be healthy. If it isn't, the updater puts the old image back, unless a
migration ran: the old code can't run on a migrated database, so then it stops and points to the backup.
"""

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString

from psycopg.rows import dict_row

from duckbuild import updates
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(minutes=5)
TICK_SECONDS = 15
# How long the new version's web app has to become healthy before the update counts as failed.
HEALTHY_WITHIN = timedelta(minutes=5)
# How long the helper has to replace the services.
REPLACED_WITHIN = timedelta(minutes=15)
KEEP_BACKUPS = 5
SOCKET = "/var/run/docker.sock"
DEPLOY_FILES = ("compose.yaml", "Caddyfile")
MIGRATIONS = "/app/duckbuild/migrations"
# The repository an image was published to, which the publish workflow writes into it.
REPOSITORY_LABEL = "dev.duckbuild.repository"
IMAGE_SETTING = re.compile(r"^\s*(?:export\s+)?DUCKBUILD_IMAGE\s*=.*$", re.MULTILINE)


class DockerError(RuntimeError):
    pass


def _tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


class Docker:
    """The few Docker commands the updater needs, through the CLI and the mounted socket."""

    def __init__(self, binary: str = "docker"):
        self.binary = binary

    def run(self, *args: str, input: str | None = None, check: bool = True) -> str:
        result = subprocess.run(
            [self.binary, *args], input=input, capture_output=True, text=True, timeout=900, check=False
        )
        if check and result.returncode:
            raise DockerError(_tail(result.stderr or result.stdout) or f"docker {args[0]} failed")
        return result.stdout

    def inspect(self, ref: str) -> dict[str, Any] | None:
        out = self.run("inspect", "--type", "container", ref, check=False)
        found = json.loads(out) if out.strip() else []
        return found[0] if found else None

    def image(self, ref: str) -> dict[str, Any] | None:
        out = self.run("image", "inspect", ref, check=False)
        found = json.loads(out) if out.strip() else []
        return found[0] if found else None

    def login(self, registry: str, user: str, token: str) -> None:
        self.run("login", registry, "--username", user, "--password-stdin", input=token)

    def pull(self, ref: str) -> None:
        self.run("pull", "--quiet", ref)

    def tag(self, image_id: str, ref: str) -> None:
        self.run("tag", image_id, ref)

    def service(self, project: str, service: str) -> dict[str, Any] | None:
        ids = self.run(
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ).split()
        return self.inspect(ids[0]) if ids else None

    def start_helper(self, name: str, image_id: str, workdir: str, command: list[str]) -> None:
        self.run("rm", "--force", name, check=False)
        self.run(
            "run",
            "--detach",
            "--name",
            name,
            "--user",
            "root",
            "--volume",
            f"{SOCKET}:{SOCKET}",
            # At the same path as on the host, since Compose resolves ./Caddyfile and the like against it.
            "--volume",
            f"{workdir}:{workdir}",
            "--workdir",
            workdir,
            image_id,
            *command,
        )

    def logs(self, name: str) -> str:
        result = subprocess.run(
            [self.binary, "logs", "--tail", "20", name],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return _tail(result.stdout + result.stderr)

    def remove(self, name: str) -> None:
        self.run("rm", "--force", name, check=False)

    def prune_images(self) -> None:
        self.run("image", "prune", "--force", check=False)

    def dump(self, container_id: str, path: Path) -> None:
        with path.open("wb") as out:
            result = subprocess.run(
                [self.binary, "exec", container_id, "pg_dump", "-U", "duckbuild", "-Fc", "duckbuild"],
                stdout=out,
                stderr=subprocess.PIPE,
                timeout=3600,
                check=False,
            )
        if result.returncode:
            path.unlink(missing_ok=True)
            raise DockerError(_tail(result.stderr.decode(errors="replace")) or "pg_dump failed")

    def read_file(self, ref: str, path: str) -> str | None:
        result = subprocess.run(
            [self.binary, "run", "--rm", "--entrypoint", "cat", ref, path],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        return result.stdout if result.returncode == 0 else None

    def list_dir(self, ref: str, path: str) -> list[str] | None:
        result = subprocess.run(
            [self.binary, "run", "--rm", "--entrypoint", "ls", ref, path],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        return result.stdout.split() if result.returncode == 0 else None

    def compose_up(self, project: str, files: list[str]) -> None:
        args = ["compose", "--project-name", project]
        for f in files:
            args += ["--file", f]
        self.run(*args, "up", "--detach", "--remove-orphans")


@dataclass(frozen=True)
class Me:
    """The updater's own container: what it runs, and the Compose project it belongs to."""

    image: str  # The reference the services run, e.g. ghcr.io/owner/duckbuild:main.
    image_id: str
    project: str
    workdir: str
    files: list[str]

    @classmethod
    def read(cls, container: dict[str, Any]) -> Me:
        labels = container["Config"].get("Labels") or {}
        return cls(
            image=container["Config"]["Image"],
            image_id=container["Image"],
            project=labels["com.docker.compose.project"],
            workdir=labels["com.docker.compose.project.working_dir"],
            files=[f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f],
        )


def version_of(image: dict[str, Any] | None) -> str:
    labels = ((image or {}).get("Config") or {}).get("Labels") or {}
    return updates.describe(
        labels.get("org.opencontainers.image.version"), labels.get("org.opencontainers.image.revision")
    )


def registry_of(ref: str) -> str:
    first = ref.split("/", 1)[0]
    return first if "/" in ref and ("." in first or ":" in first or first == "localhost") else "docker.io"


def helper_name(project: str, update: dict[str, Any]) -> str:
    return f"{project}-update-{update['id']}{'-rollback' if update['status'] == 'rolling_back' else ''}"


class Updater:
    def __init__(self, settings: Settings, docker: Docker | None = None, hostname: str | None = None):
        self.settings = settings
        self.docker = docker or Docker()
        self.hostname = hostname or os.environ.get("HOSTNAME", "")
        self.base_url = settings.base_url
        # The migrations each image ships, by image ID, so an image is read once.
        self.migrations: dict[str, list[str] | None] = {}

    def connect(self) -> Conn:
        return Conn.connect(self.settings.database_url, autocommit=True, row_factory=dict_row)

    def run_forever(self) -> None:
        user, token = os.environ.get("DUCKBUILD_REGISTRY_USER"), os.environ.get("DUCKBUILD_REGISTRY_TOKEN")
        me = self.me()
        if token and me:
            try:
                self.docker.login(registry_of(me.image), user or "duckbuild", token)
            except DockerError as e:
                log.error("Couldn't sign in to %s: %s", registry_of(me.image), e)
        log.info("Updater following %s", me.image if me else "nothing: not running under Compose")
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("Checking for updates failed; retrying shortly")
            time.sleep(TICK_SECONDS)

    def me(self) -> Me | None:
        container = self.docker.inspect(self.hostname) if self.hostname else None
        if container is None or "com.docker.compose.project" not in (container["Config"].get("Labels") or {}):
            return None
        return Me.read(container)

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        me = self.me()
        with self.connect() as conn:
            if me is None:
                conn.execute("update instance set updater_seen_at = now(), update_image = null")
                return
            # A different image than last time: what was found before, and any error, belong to the old one.
            conn.execute(
                "update instance set update_check_requested_at = coalesce(update_check_requested_at, now())"
                " where update_running_id is not null and update_running_id <> %s and update_mode <> 'off'",
                (me.image_id,),
            )
            conn.execute(
                "update instance set updater_seen_at = now(), update_image = %s, update_running_id = %s,"
                " update_running_version = %s",
                (me.image, me.image_id, version_of(self.docker.image(me.image_id))),
            )
            update = updates.active(conn)
            if update is not None:
                self.advance(conn, me, update, now)
                return
            instance = self.instance(conn)
            if instance["update_track"] is None and self.published(me):
                # First run: follow the track the services were started on, as .env named it.
                tag = updates.split_image(me.image)[1]
                conn.execute(
                    "update instance set update_track = %s", (tag if tag in updates.TRACKS else "stable",)
                )
                instance = self.instance(conn)
            due = instance["update_check_requested_at"] is not None or (
                instance["update_mode"] != "off"
                and (
                    instance["update_checked_at"] is None
                    or now - instance["update_checked_at"] >= CHECK_EVERY
                )
            )
            if due:
                self.check(conn, me, now)
                instance = self.instance(conn)
            if self.should_install(conn, instance, now):
                self.begin(conn, me, instance, now)

    @staticmethod
    def instance(conn: Conn) -> dict[str, Any]:
        row = conn.execute("select * from instance").fetchone()
        assert row is not None
        return row

    # Checking

    def published(self, me: Me) -> bool:
        """Whether the services run an image pulled from a registry, rather than one built on the host.

        A published image records the repository it went to. Docker's registry digests alone aren't enough: with
        its containerd image store, a pulled image can have none.
        """
        running = self.docker.image(me.image_id)
        if running is None:
            return True
        labels = (running.get("Config") or {}).get("Labels") or {}
        return bool(labels.get(REPOSITORY_LABEL) or running.get("RepoDigests"))

    def repository(self, me: Me) -> str:
        """Where the running image was published, as it says itself, so a fork's images follow the fork."""
        labels = ((self.docker.image(me.image_id) or {}).get("Config") or {}).get("Labels") or {}
        return labels.get(REPOSITORY_LABEL) or updates.split_image(me.image)[0]

    def check(self, conn: Conn, me: Me, now: datetime) -> None:
        if not self.published(me):
            # Built on the host, never pulled: there's nowhere to update from.
            conn.execute(
                "update instance set update_checked_at = %s, update_check_requested_at = null,"
                " update_check_error = %s, update_available_id = null, update_available_version = null",
                (now, f"{me.image} was built on this host, so there's no registry to check."),
            )
            return
        target = f"{self.repository(me)}:{updates.track(self.instance(conn))}"
        try:
            self.docker.pull(target)
            image = self.docker.image(target)
            if image is None:
                raise DockerError(f"{target} wasn't there after pulling it.")
        except DockerError as e:
            conn.execute(
                "update instance set update_checked_at = %s, update_check_requested_at = null,"
                " update_target = %s, update_check_error = %s",
                (now, target, f"Couldn't pull {target}: {e}"),
            )
            return
        labels = (image.get("Config") or {}).get("Labels") or {}
        conn.execute(
            "update instance set update_checked_at = %s, update_check_requested_at = null,"
            " update_check_error = null, update_target = %s, update_available_id = %s,"
            " update_available_version = %s, update_stable_is_main = %s, update_blocked = %s",
            (
                now,
                target,
                image["Id"],
                version_of(image),
                target.endswith(":stable") and labels.get("org.opencontainers.image.version") == "main",
                None if image["Id"] == me.image_id else self.behind(conn, target, image["Id"]),
            ),
        )
        instance = self.instance(conn)
        if (
            instance["update_mode"] == "notify"
            and updates.available(instance)
            and not instance["update_blocked"]
            and instance["update_notified_id"] != image["Id"]
        ):
            updates.alert_available(conn, self.base_url, instance)
            conn.execute("update instance set update_notified_id = %s", (image["Id"],))

    def behind(self, conn: Conn, ref: str, image_id: str) -> str | None:
        """Why an image can't run on this database: it has migrations the image doesn't know. None if it can."""
        if image_id not in self.migrations:
            self.migrations[image_id] = self.docker.list_dir(ref, MIGRATIONS)
        known = self.migrations[image_id]
        if known is None:
            return None  # Couldn't tell; the health check after installing still guards it.
        applied = {r["name"] for r in conn.execute("select name from schema_migrations").fetchall()}
        unknown = applied - set(known)
        if not unknown:
            return None
        return (
            f"This version is behind the database, which a newer version has migrated ({len(unknown)} migration"
            f"{'' if len(unknown) == 1 else 's'} it doesn't know). It installs once a newer one is published."
        )

    def should_install(self, conn: Conn, instance: dict[str, Any], now: datetime) -> bool:
        if not updates.available(instance) or instance["update_blocked"]:
            if instance["update_install_requested_at"] is not None:
                conn.execute("update instance set update_install_requested_at = null")
            return False
        if instance["update_install_requested_at"] is not None:
            return True
        if instance["update_mode"] != "auto" or not updates.window(instance).contains(now):
            return False
        # An image that already failed waits for an admin, or for a newer one.
        last = conn.execute(
            "select status from updates where to_id = %s order by id desc limit 1",
            (instance["update_available_id"],),
        ).fetchone()
        return last is None or last["status"] not in ("failed", "rolled_back")

    # Installing

    def begin(self, conn: Conn, me: Me, instance: dict[str, Any], now: datetime) -> None:
        update = conn.execute(
            "insert into updates (image, from_image, from_id, from_version, to_id, to_version, requested_by)"
            " values (%s, %s, %s, %s, %s, %s, %s) returning *",
            (
                instance["update_target"],
                me.image,
                me.image_id,
                instance["update_running_version"],
                instance["update_available_id"],
                instance["update_available_version"],
                instance["update_install_requested_by"] if instance["update_install_requested_at"] else None,
            ),
        ).fetchone()
        assert update is not None
        conn.execute(
            "update instance set runs_paused_at = now(), update_install_requested_at = null,"
            " update_install_requested_by = null"
        )
        log.info("Updating to %s once running runs finish", update["to_version"])
        self.advance(conn, me, update, now)

    def advance(self, conn: Conn, me: Me, update: dict[str, Any], now: datetime) -> None:
        match update["status"]:
            case "waiting":
                if updates.running_runs(conn):
                    return
                self.install(conn, me, update, now)
            case "installing" | "rolling_back":
                self.settle(conn, me, update, now)

    def install(self, conn: Conn, me: Me, update: dict[str, Any], now: datetime) -> None:
        if me.image_id != update["from_id"]:
            self.finish(
                conn, update, "failed", "Something else replaced the services before the update started."
            )
            return
        backup = f"backups/duckbuild-{now:%Y%m%d-%H%M%S}.dump"
        update = self._set(
            conn,
            update,
            "status = 'installing', installed_at = %s, backup = %s,"
            " migrations = (select count(*) from schema_migrations)",
            now,
            backup,
        )
        log.info("Installing %s; backing up to %s", update["to_version"], backup)
        self.start_helper(me, update, update["image"], ["--backup", backup])

    def start_helper(self, me: Me, update: dict[str, Any], image: str, extra: list[str]) -> None:
        """Have the helper start the services on an image: the update's, or on a rollback the one before."""
        command = ["duckbuild", "install-update", "--image", image, "--project", me.project]
        for f in me.files:
            command += ["--file", f]
        try:
            self.docker.start_helper(
                helper_name(me.project, update), me.image_id, me.workdir, command + extra
            )
        except DockerError as e:
            # Its own image is always on the host, so this is Docker itself failing.
            raise DockerError(f"Couldn't start the helper: {e}") from e

    def settle(self, conn: Conn, me: Me, update: dict[str, Any], now: datetime) -> None:
        rolling_back = update["status"] == "rolling_back"
        target = update["from_id"] if rolling_back else update["to_id"]
        name = helper_name(me.project, update)
        since = now - update["installed_at"]
        if me.image_id != target:
            # Not replaced yet: the helper is still at work, or it failed before it got that far.
            helper = self.docker.inspect(name)
            state = (helper or {}).get("State") or {}
            if helper is not None and not state.get("Running") and state.get("ExitCode"):
                self.failed(
                    conn,
                    me,
                    update,
                    f"The update stopped before replacing the services:\n{self.docker.logs(name)}",
                )
            elif since >= REPLACED_WITHIN:
                self.failed(conn, me, update, "The services weren't replaced in time.")
            return
        web = self.docker.service(me.project, "web")
        if web is not None and web["Image"] == target and _healthy(web):
            self.docker.remove(name)
            if rolling_back:
                self.finish(conn, update, "rolled_back", update["error"])
            else:
                self.finish(conn, update, "done", None)
                self.docker.prune_images()
            return
        if since < HEALTHY_WITHIN:
            return
        self.docker.remove(name)
        if rolling_back:
            self.failed(
                conn, me, update, f"{update['error']}\nPutting the old version back didn't help either."
            )
            return
        error = "The web app wasn't healthy five minutes after the update."
        migrated = conn.execute("select count(*) as n from schema_migrations").fetchone()
        assert migrated is not None
        if migrated["n"] != update["migrations"]:
            self.failed(
                conn,
                me,
                update,
                f"{error} The new version had already migrated the database, so the old one can't run on it."
                f" To go back, restore {update['backup']} and run the old image.",
            )
            return
        log.warning("%s Putting %s back.", error, update["from_version"])
        # Pulling may have moved the old reference's tag on, so point it back at the old image first.
        previous = update["from_image"] or me.image
        self.docker.tag(update["from_id"], previous)
        update = self._set(conn, update, "status = 'rolling_back', installed_at = %s, error = %s", now, error)
        self.start_helper(me, update, previous, [])

    def failed(self, conn: Conn, me: Me, update: dict[str, Any], error: str) -> None:
        self.docker.remove(helper_name(me.project, update))
        self.finish(conn, update, "failed", error)

    def finish(self, conn: Conn, update: dict[str, Any], status: str, error: str | None) -> None:
        update = self._set(conn, update, "status = %s, error = %s, finished_at = now()", status, error)
        conn.execute("update instance set runs_paused_at = null")
        if status == "done":
            log.info("Updated to %s", update["to_version"])
            return
        log.error("Updating to %s: %s", update["to_version"], error)
        updates.alert_failed(conn, self.base_url, update)

    @staticmethod
    def _set(conn: Conn, update: dict[str, Any], assignments: LiteralString, *values: Any) -> dict[str, Any]:
        row = conn.execute(
            f"update updates set {assignments} where id = %s returning *", (*values, update["id"])
        ).fetchone()
        assert row is not None
        return row


def _healthy(container: dict[str, Any]) -> bool:
    state = container.get("State") or {}
    health = state.get("Health")
    return bool(state.get("Running")) and (health is None or health.get("Status") == "healthy")


def main(settings: Settings) -> None:
    Updater(settings).run_forever()


# The helper: `duckbuild install-update`, run by the updater in a container of its own.


def install(
    docker: Docker, *, image: str, project: str, workdir: Path, files: list[str], backup: str | None
) -> None:
    """Back up Postgres, copy the image's deploy files beside .env, and replace the services."""
    owner = workdir.stat()
    if backup:
        postgres = docker.service(project, "postgres")
        if postgres is None:
            raise DockerError("Couldn't find the postgres service to back up.")
        target = workdir / backup
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chown(target.parent, owner.st_uid, owner.st_gid)
        print(f"Backing up Postgres to {target}", flush=True)
        docker.dump(postgres["Id"], target)
        os.chown(target, owner.st_uid, owner.st_gid)
        target.chmod(0o600)
        for old in sorted(target.parent.glob("duckbuild-*.dump"))[:-KEEP_BACKUPS]:
            old.unlink()
    for name in DEPLOY_FILES:
        path = workdir / name
        # Only the compose.yaml Compose actually reads; extra settings belong in compose.override.yaml.
        if name == "compose.yaml" and files and str(path) not in files:
            continue
        content = docker.read_file(image, f"/app/deploy/{name}")
        if content is None:
            continue  # An image from before deploy files were bundled.
        if not path.exists() or path.read_text() != content:
            print(f"Updating {name}", flush=True)
            path.write_text(content)
            os.chown(path, owner.st_uid, owner.st_gid)
    set_image(workdir / ".env", image, owner)
    print(f"Starting the services on {image}", flush=True)
    docker.compose_up(project, files)


def set_image(env: Path, image: str, owner: os.stat_result) -> None:
    """Point DUCKBUILD_IMAGE in .env at the image, so a `docker compose up` by hand starts the same one."""
    text = env.read_text() if env.exists() else ""
    line = f"DUCKBUILD_IMAGE={image}"
    if IMAGE_SETTING.search(text):
        new = IMAGE_SETTING.sub(line, text, count=1)
    else:
        new = text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    if new == text:
        return
    print(f"Setting {line} in .env", flush=True)
    mode = env.stat().st_mode & 0o777 if env.exists() else 0o600
    env.write_text(new)
    env.chmod(mode)
    os.chown(env, owner.st_uid, owner.st_gid)
