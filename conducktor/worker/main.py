"""The worker: claims queued runs one environment at a time and runs them."""

import logging
import os
import shlex
import shutil
import socket
import time
from pathlib import Path
from typing import Any

import psycopg
from psycopg import errors
from psycopg.rows import dict_row

from conducktor import alerts, db, runs, sealing, steps
from conducktor.db import Conn
from conducktor.settings import Settings
from conducktor.worker import artifacts, git, process, profiles, versions
from conducktor.worker.errors import RunError
from conducktor.worker.motherduck import prepare_account

log = logging.getLogger(__name__)

STALE_AFTER = "2 minutes"
# Commands that write to MotherDuck and so need a token and a matching DuckDB version.


def shown_command(args: list[str], target: str, state_args: list[str]) -> str:
    """The command as a person would type it: the step, the target and any defer, without internal paths.

    dbt still gets --project-dir and --profiles-dir; they point into the run's scratch directory and only
    make the log hard to read.
    """
    shown = ["dbt", *args, "--target", target]
    if state_args:
        run_dir = Path(state_args[1])
        shown += ["--state", f"<run {run_dir.name}>", "--defer"]
    return shlex.join(shown).replace("'<run ", "<run ").replace(">'", ">")


def kept_summary(kept: list[str]) -> str:
    """One short line for what was kept: the JSON artifacts by name, the rest as a count."""
    named = [k for k in kept if "/" not in k]
    others = len(kept) - len(named)
    parts = named + ([f"{others} metadata files"] if others else [])
    return f"Kept {len(kept)} artifacts: {', '.join(parts)}"


class Worker:
    def __init__(self, settings: Settings, name: str | None = None, release_lookup=git.github_release_tag):
        self.settings = settings
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.release_lookup = release_lookup
        self.heartbeat_seconds = 10.0
        # Swappable so tests don't reach MotherDuck.
        self.prepare_account = prepare_account

    def connect(self, autocommit: bool = True) -> Conn:
        return Conn.connect(self.settings.database_url, autocommit=autocommit, row_factory=dict_row)

    # The queue

    def reap_stale(self, conn: Conn) -> None:
        """Fail runs whose worker stopped sending heartbeats."""
        for row in conn.execute(
            "update runs set status = 'error', finished_at = now(),"
            " error = 'The worker running this stopped responding.'"
            f" where status = 'running' and heartbeat_at < now() - interval '{STALE_AFTER}' returning id"
        ).fetchall():
            log.warning("Run %s marked as errored: its worker stopped responding", row["id"])
            self._settle_steps(conn, row["id"], "error")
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
                " ) returning *",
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
            log.info("Run %s in environment %s", run["id"], run["environment_id"])
            self.execute(conn, run)
            return True

    def run_forever(self) -> None:
        log.info("Worker %s waiting for runs", self.name)
        with self.connect() as listener:
            listener.execute(f"listen {runs.NOTIFY_CHANNEL}")
            while True:
                db.check_schema(listener)
                # Runs and alert email are handled separately, so a failure in one never holds up the other.
                try:
                    while self.run_once():
                        pass
                except Exception:
                    log.exception("Running queued runs failed; retrying shortly")
                    time.sleep(5)
                try:
                    self.deliver_alerts()
                except Exception:
                    log.exception("Delivering alert email failed; retrying shortly")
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

            run_steps = conn.execute(
                "select position, args from run_steps where run_id = %s order by position", (run["id"],)
            ).fetchall()
            online = any(step["args"][0] not in steps.OFFLINE for step in run_steps)
            try:
                supported = versions.supported_duckdb_version(self.settings.duckdb_version_url)
            except RunError:
                if online:
                    raise
                supported = None  # Offline steps don't connect, so they can run without knowing.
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
                # dbt connects to the target and attaches everything at start-up, so they have to exist first.
                # This only adds: an empty target database, or a share that was shared but not attached.
                attachments = conn.execute(
                    "select alias, source from environment_attachments where environment_id = %s order by alias",
                    (env["id"],),
                ).fetchall()
                for note in self.prepare_account(
                    token, env["target_database"], attachments, self.settings.work_dir
                ):
                    log_writer.write(f"{note} for {env['service_account']}")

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

            base = [
                "--project-dir",
                str(project_dir),
                "--profiles-dir",
                str(profiles_dir),
                "--target",
                env["dbt_target"],
            ]
            run_steps = self._with_deps(conn, run["id"], run_steps, project_dir)
            state_args = self._state_args(conn, run, log_writer)
            child_env = self._child_env(run_dir, token)
            dest = artifacts.run_artifacts_dir(self.settings.artifacts_dir, run["id"])
            status, exit_code, kept_manifest = "success", 0, False
            for step in run_steps:
                position, args = step["position"], step["args"]
                conn.execute(
                    "update run_steps set status = 'running', started_at = now() where run_id = %s and position = %s",
                    (run["id"], position),
                )
                # Our flags go last, so they work after nested commands like `source freshness`.
                argv = [str(dbt), *args, *base, *(state_args if args[0] in steps.DEFERRABLE else [])]
                log_writer.write(
                    f"Step {position} of {len(run_steps)}"
                    + (
                        " (installs the project's packages; every run does this first)"
                        if step.get("automatic")
                        else ""
                    )
                )
                log_writer.write(
                    "$ "
                    + shown_command(
                        args, env["dbt_target"], state_args if args[0] in steps.DEFERRABLE else []
                    )
                )
                (project_dir / "target" / "run_results.json").unlink(missing_ok=True)
                exit_code, cancelled = process.run(
                    argv,
                    cwd=project_dir,
                    env=child_env,
                    log=log_writer,
                    should_cancel=heartbeat.cancel_requested.is_set,
                )
                kept = artifacts.collect(project_dir / "target", dest, step=position)
                if kept:
                    log_writer.write(kept_summary(kept))
                kept_manifest = kept_manifest or "manifest.json" in kept
                artifacts.load_results(
                    conn,
                    run["id"],
                    dest / "steps" / str(position) / "run_results.json",
                    position,
                    manifest=dest / "manifest.json",
                )

                if cancelled:
                    step_status = "cancelled"
                elif exit_code == 0:
                    step_status = "success"
                elif exit_code == 1:
                    step_status = "failed"
                else:
                    step_status = "error"
                conn.execute(
                    "update run_steps set status = %s, exit_code = %s, finished_at = now()"
                    " where run_id = %s and position = %s",
                    (step_status, exit_code, run["id"], position),
                )
                if step_status != "success":
                    status = step_status
                    break

            self._settle_steps(conn, run["id"], status)
            self._finish(conn, run["id"], status, exit_code=exit_code)
            if (
                status == "success"
                and kept_manifest
                and any(step["args"][0] in steps.STATE for step in run_steps)
            ):
                conn.execute(
                    "insert into environment_state (environment_id, run_id, git_sha) values (%s, %s, %s)"
                    " on conflict (environment_id) do update"
                    " set run_id = excluded.run_id, git_sha = excluded.git_sha, updated_at = now()",
                    (env["id"], run["id"], sha),
                )
        except KeyboardInterrupt:
            log_writer.write("Run stopped: the worker was shut down.")
            self._settle_steps(conn, run["id"], "error")
            self._finish(conn, run["id"], "error", error="The worker was shut down during this run.")
            raise
        except RunError as e:
            log_writer.write(f"Run stopped: {e}")
            self._settle_steps(conn, run["id"], "error")
            self._finish(conn, run["id"], "error", error=str(e))
        except Exception as e:
            log.exception("Run %s failed unexpectedly", run["id"])
            log_writer.write("Run stopped by an internal error; see the worker log.")
            self._settle_steps(conn, run["id"], "error")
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
            # dbt only colors a terminal by default; the run page renders these codes as colors.
            "FORCE_COLOR": "1",
            "CLICOLOR_FORCE": "1",
        }
        if token:
            env["MOTHERDUCK_TOKEN"] = token
        return env

    def _with_deps(
        self, conn: Conn, run_id: int, run_steps: list[dict[str, Any]], project_dir: Path
    ) -> list[dict[str, Any]]:
        """Put `dbt deps` first when the project declares packages, unless a step already runs it.

        Each run starts from a clean checkout, so packages have to be installed every time. The step is
        recorded like any other, so the run page shows its output and timing, and a failure stops the run.
        """
        declares = any((project_dir / name).is_file() for name in steps.PACKAGE_FILES)
        if not declares or any(step["args"][0] == "deps" for step in run_steps):
            return run_steps
        # Make room at position 1: negate first so the shift never collides with the primary key.
        conn.execute("update run_steps set position = -position where run_id = %s", (run_id,))
        conn.execute("update run_steps set position = 1 - position where run_id = %s", (run_id,))
        conn.execute("insert into run_steps (run_id, position, args) values (%s, 1, %s)", (run_id, ["deps"]))
        shifted = [{**step, "position": step["position"] + 1} for step in run_steps]
        return [{"position": 1, "args": ["deps"], "automatic": True}, *shifted]

    def _settle_steps(self, conn: Conn, run_id: int, status: str) -> None:
        """Close out steps a run won't finish: the one running takes the run's status, the rest are skipped."""
        conn.execute(
            "update run_steps set status = case when status = 'running' then %s::step_status"
            " when %s = 'cancelled' then 'cancelled' else 'skipped' end,"
            " finished_at = case when status = 'running' then now() else finished_at end"
            " where run_id = %s and status in ('pending', 'running')",
            (status if status != "success" else "error", status, run_id),
        )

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
