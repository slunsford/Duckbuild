"""The worker: claims queued runs one environment at a time and runs them."""

import logging
import os
import shutil
import socket
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg import errors
from psycopg.rows import dict_row

from conducktor import alerts, runs, sealing
from conducktor.db import Conn
from conducktor.settings import Settings
from conducktor.worker import artifacts, git, process, profiles, versions
from conducktor.worker.errors import RunError

log = logging.getLogger(__name__)

STALE_AFTER = "2 minutes"
# Commands that write to MotherDuck and so need a token and a matching DuckDB version.
OFFLINE_COMMANDS = {"parse"}
# Successful runs of these leave a manifest worth deferring to.
STATE_COMMANDS = {"build", "run", "seed", "snapshot"}


class Worker:
    def __init__(self, settings: Settings, name: str | None = None, release_lookup=git.github_release_tag):
        self.settings = settings
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.release_lookup = release_lookup
        self.heartbeat_seconds = 10.0

    def connect(self, autocommit: bool = True) -> Conn:
        return Conn.connect(self.settings.database_url, autocommit=autocommit, row_factory=dict_row)

    # The queue

    def reap_stale(self, conn: Conn) -> None:
        """Fail runs whose worker stopped sending heartbeats."""
        for row in conn.execute(
            "update runs set status = 'error', finished_at = now(),"
            " error = 'The worker running this stopped responding.'"
            f" where status = 'running' and heartbeat_at < now() - interval '{STALE_AFTER}' returning id"
        ):
            log.warning("Run %s marked as errored: its worker stopped responding", row["id"])
            self._alert(conn, row["id"])

    def claim(self, conn: Conn) -> dict[str, Any] | None:
        try:
            return conn.execute(
                "update runs set status = 'running', started_at = now(), heartbeat_at = now(), worker = %s"
                " where id = ("
                "   select r.id from runs r where r.status = 'queued'"
                "   and not exists (select 1 from runs x where x.environment_id = r.environment_id"
                "                   and x.status = 'running')"
                "   order by r.queued_at, r.id limit 1 for update skip locked"
                " ) returning *, command::text as command",
                (self.name,),
            ).fetchone()
        except errors.UniqueViolation:
            # Another worker started a run in the same environment first.
            return None

    def run_once(self) -> bool:
        """Claim and execute one run. Returns False if nothing could be claimed."""
        with self.connect() as conn:
            self.reap_stale(conn)
            run = self.claim(conn)
            if run is None:
                return False
            log.info("Run %s: dbt %s in environment %s", run["id"], run["command"], run["environment_id"])
            self.execute(conn, run)
            return True

    def run_forever(self) -> None:
        log.info("Worker %s waiting for runs", self.name)
        with self.connect() as listener:
            listener.execute(f"listen {runs.NOTIFY_CHANNEL}")
            while True:
                try:
                    while self.run_once():
                        pass
                    self.deliver_alerts()
                except Exception:
                    log.exception("Worker loop failed; retrying shortly")
                    time.sleep(5)
                # Wake on a notification, or poll every few seconds in case one was missed.
                for _ in listener.notifies(timeout=5.0, stop_after=1):
                    pass

    # A run

    def execute(self, conn: Conn, run: dict[str, Any]) -> None:
        run_dir = self.settings.work_dir / "runs" / str(run["id"])
        token: str | None = None
        log_writer = process.RunLog(conn, run["id"])
        heartbeat = process.Heartbeat(self.connect, run["id"], self.heartbeat_seconds)
        heartbeat.start()
        try:
            env = conn.execute(
                "select e.*, e.ref_kind::text as ref_kind, s.sealed from environments e"
                " left join secrets s on s.id = e.token_secret_id where e.id = %s",
                (run["environment_id"],),
            ).fetchone()
            assert env is not None
            instance = conn.execute("select repo_url, dbt_project_dir from instance").fetchone()
            assert instance is not None

            online = run["command"] not in OFFLINE_COMMANDS
            try:
                supported = versions.supported_duckdb_version(self.settings.duckdb_version_url)
            except RunError:
                if online:
                    raise
                supported = None  # A parse doesn't connect, so it can run without knowing.
            choice = versions.choose_dbt(self.settings.dbt_dir, env["dbt_version"], supported)
            log_writer.write(
                f"Using dbt {choice.dbt_version} ({'pinned' if choice.pinned else 'newest that works'}),"
                f" which bundles DuckDB {choice.duckdb_version}"
                + (f"; MotherDuck supports up to {supported}" if supported else "")
            )
            dbt = choice.binary
            if online:
                token = self._open_token(env)
                log_writer.secrets.append(token)

            if not instance["repo_url"]:
                raise RunError("Set the repository in Admin → Repository first.")
            log_writer.write(f"Fetching {instance['repo_url']}")
            mirror = git.update_mirror(self.settings.work_dir, instance["repo_url"])
            ref, sha = git.resolve(
                mirror, instance["repo_url"], env["ref_kind"], env["ref_name"], self.release_lookup
            )
            conn.execute(
                "update runs set git_ref = %s, git_sha = %s, dbt_version = %s, duckdb_version = %s"
                " where id = %s",
                (ref, sha, choice.dbt_version, choice.duckdb_version, run["id"]),
            )
            log_writer.write(f"Checking out {ref} at {sha[:12]}")
            shutil.rmtree(run_dir, ignore_errors=True)
            checkout = run_dir / "repo"
            git.export(mirror, sha, checkout)
            project_dir = (checkout / instance["dbt_project_dir"]).resolve()
            if not project_dir.is_relative_to(checkout.resolve()):
                raise RunError("The dbt project directory must be inside the repository.")

            profiles_dir = run_dir / "profiles"
            profiles_dir.mkdir(parents=True)
            attachments = conn.execute(
                "select alias, source from environment_attachments where environment_id = %s order by alias",
                (env["id"],),
            ).fetchall()
            (profiles_dir / "profiles.yml").write_text(
                profiles.render(profiles.profile_name(project_dir), env, attachments)
            )

            argv = [
                str(dbt),
                run["command"],
                "--project-dir",
                str(project_dir),
                "--profiles-dir",
                str(profiles_dir),
                "--target",
                env["dbt_target"],
                *run["args"],
                *self._state_args(conn, run, log_writer),
            ]
            log_writer.write("$ " + " ".join(["dbt", *argv[1:]]))
            exit_code, cancelled = process.run(
                argv,
                cwd=project_dir,
                env=self._child_env(run_dir, token),
                log=log_writer,
                should_cancel=heartbeat.cancel_requested.is_set,
            )

            kept = artifacts.collect(
                project_dir / "target", artifacts.run_artifacts_dir(self.settings.artifacts_dir, run["id"])
            )
            if kept:
                log_writer.write(f"Kept artifacts: {', '.join(kept)}")
            artifacts.load_results(
                conn,
                run["id"],
                artifacts.run_artifacts_dir(self.settings.artifacts_dir, run["id"]) / "run_results.json",
            )

            if cancelled:
                status = "cancelled"
            elif exit_code == 0:
                status = "success"
            elif exit_code == 1:
                status = "failed"
            else:
                status = "error"
            self._finish(conn, run["id"], status, exit_code=exit_code)
            if status == "success" and run["command"] in STATE_COMMANDS and "manifest.json" in kept:
                conn.execute(
                    "insert into environment_state (environment_id, run_id, git_sha) values (%s, %s, %s)"
                    " on conflict (environment_id) do update"
                    " set run_id = excluded.run_id, git_sha = excluded.git_sha, updated_at = now()",
                    (env["id"], run["id"], sha),
                )
        except RunError as e:
            log_writer.write(f"Run stopped: {e}")
            self._finish(conn, run["id"], "error", error=str(e))
        except Exception as e:
            log.exception("Run %s failed unexpectedly", run["id"])
            log_writer.write("Run stopped by an internal error; see the worker log.")
            self._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
        finally:
            heartbeat.stop()
            log_writer.flush()
            shutil.rmtree(run_dir, ignore_errors=True)
        self._alert(conn, run["id"])

    def _alert(self, conn: Conn, run_id: int) -> None:
        try:
            with conn.transaction():
                alerts.on_run_finished(conn, run_id, self.settings.base_url)
        except Exception:
            log.exception("Couldn't evaluate alerts for run %s", run_id)

    def deliver_alerts(self) -> int:
        with self.connect() as conn:
            return alerts.deliver_pending(conn, self.settings)

    def _open_token(self, env: dict[str, Any]) -> str:
        if env["sealed"] is None:
            raise RunError("The environment has no service account token.")
        if not self.settings.secrets_private_key:
            raise RunError("The worker has no CONDUCKTOR_SECRETS_PRIVATE_KEY, so it can't open tokens.")
        try:
            return sealing.open_sealed(self.settings.secrets_private_key, bytes(env["sealed"]))
        except Exception:
            raise RunError(
                "The token couldn't be opened. Was the key pair changed? Set the token again."
            ) from None

    def _state_args(self, conn: Conn, run: dict[str, Any], log_writer: process.RunLog) -> list[str]:
        if run["job_id"] is None:
            return []
        row = conn.execute(
            "select j.defer_environment_id, s.run_id, e.name from jobs j"
            " left join environment_state s on s.environment_id = j.defer_environment_id"
            " left join environments e on e.id = j.defer_environment_id where j.id = %s",
            (run["job_id"],),
        ).fetchone()
        if row is None or row["defer_environment_id"] is None:
            return []
        state_dir = artifacts.run_artifacts_dir(self.settings.artifacts_dir, row["run_id"] or 0)
        if row["run_id"] is None or not (state_dir / "manifest.json").is_file():
            log_writer.write(f"{row['name']} has no successful run to defer to yet; running without --defer.")
            return []
        conn.execute("update runs set defer_run_id = %s where id = %s", (row["run_id"], run["id"]))
        log_writer.write(f"Deferring to {row['name']}, run {row['run_id']}")
        return ["--state", str(state_dir), "--defer"]

    def _child_env(self, run_dir: Path, token: str | None) -> dict[str, str]:
        """A clean environment: nothing from the worker's own, so its private key never reaches dbt."""
        home = run_dir / "home"
        home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "DO_NOT_TRACK": "1",
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        }
        if token:
            env["MOTHERDUCK_TOKEN"] = token
        return env

    def _finish(
        self, conn: Conn, run_id: int, status: str, *, exit_code: int | None = None, error: str | None = None
    ) -> None:
        conn.execute(
            "update runs set status = %s, finished_at = now(), exit_code = %s, error = %s"
            " where id = %s and status = 'running'",
            (status, exit_code, error, run_id),
        )


def main(settings: Settings) -> None:
    worker = Worker(settings)
    with psycopg.connect(settings.database_url):
        pass  # Fail fast if the database can't be reached.
    worker.run_forever()
