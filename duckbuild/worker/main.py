"""The worker: claims queued runs and tasks and carries them out, one thing at a time (see `places`)."""

import json
import logging
import os
import shlex
import shutil
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import psycopg
from psycopg import errors, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from duckbuild import (
    alerts,
    audit,
    ci,
    db,
    deployments,
    diffs,
    github,
    hosts,
    ingest,
    invites,
    job_webhooks,
    landings,
    local,
    push,
    reconcile,
    reruns,
    runs,
    sealing,
    steps,
    webhooks,
)
from duckbuild.db import Conn
from duckbuild.settings import Settings
from duckbuild.worker import (
    artifacts,
    dbt_install,
    dive_api,
    flight_api,
    flight_live,
    git,
    guide_api,
    places,
    previews,
    process,
    profiles,
    versions,
)
from duckbuild.worker import (
    checks as check_work,
)
from duckbuild.worker import diff as data_diff
from duckbuild.worker import diff_queries as diff_query_work
from duckbuild.worker import dives as dive_work
from duckbuild.worker import docs as docs_site
from duckbuild.worker import flights as flight_work
from duckbuild.worker import guides as guide_work
from duckbuild.worker import history as history_work
from duckbuild.worker import semantic as semantic_work
from duckbuild.worker.errors import Blocked, Cancelled, RunError
from duckbuild.worker.motherduck import (
    CREATED,
    attach_share,
    check_account,
    count_rows,
    drop_pr_database,
    drop_pr_schemas,
    prepare_account,
    read_account,
    read_relations,
    run_statements,
    share_url,
    sync_semantic_share,
)

log = logging.getLogger(__name__)

STALE_AFTER = "2 minutes"
# How many runs one worker follows at once while they wait on flights.
MOST_BESIDE = 10
# How long a stopping worker gives those to record that they stopped.
STOP_SECONDS = 10.0
# A reconcile read or apply that hasn't finished in this long was left by a worker that stopped.
RECONCILE_STALE_AFTER = "15 minutes"
# Seconds before the worker first looks for webhook deliveries that didn't arrive, and between looks.
REDELIVER_FIRST = 60.0
REDELIVER_EVERY = 300.0
# A run's environment with its project and the connection it runs as: the sealed token, never opened here.
ENVIRONMENT_FOR_RUN = (
    "select e.*, e.ref_kind::text as ref_kind, c.name as connection_name, c.username, s.sealed,"
    " p.flights_dir, p.guides_dir, p.dives_dir"
    " from environments e join connections c on c.id = e.connection_id join projects p on p.id = e.project_id"
    " left join secrets s on s.id = c.token_secret_id where e.id = %s"
)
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


class Checkout(NamedTuple):
    """The commit a run works from, and where it's checked out."""

    ref: str
    sha: str
    path: Path


class DbtSteps:
    """The dbt steps of one run: the dbt it uses, its profile, and what its commands leave behind. The run's other
    steps can come before or after them."""

    def __init__(
        self,
        worker: Worker,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        project: dict[str, Any],
        run_dir: Path,
        log_writer: process.RunLog,
        heartbeat: process.Heartbeat,
    ) -> None:
        self.worker, self.conn, self.run, self.env = worker, conn, run, env
        self.project, self.run_dir = project, run_dir
        self.log, self.heartbeat = log_writer, heartbeat
        self.token: str | None = None
        self.online = False
        self.project_dir = run_dir
        self.dest = artifacts.run_artifacts_dir(worker.settings.artifacts_dir, run["id"])
        self.base: list[str] = []
        self.state_args: list[str] = []
        self.child_env: dict[str, str] = {}
        self.prepared = self.started = self.nothing_to_build = False
        self.kept_manifest = False
        self.ran: list[tuple[str, bool]] = []
        # The dbt commands an earlier run finished for this one.
        self.carried: list[str] = []
        self.expected = 0

    @property
    def built(self) -> bool:
        """Whether every dbt step succeeded and one of them built something others can defer to."""
        return (
            len(self.ran) >= self.expected
            and all(ok for _, ok in self.ran)
            and any(command in steps.STATE for command in [*self.carried, *(c for c, _ in self.ran)])
        )

    def choose(self, online: bool) -> None:
        """Pick the run's dbt and check MotherDuck supports its DuckDB."""
        try:
            supported = versions.supported_duckdb_version(self.worker.settings.duckdb_version_url)
        except RunError:
            if online:
                raise
            supported = None  # Offline steps don't connect, so they can run without knowing.
        choice = self.worker.choose_dbt(self.conn, self.env, supported, self.log)
        self.log.write(
            f"Using dbt {choice.dbt_version} ({'pinned' if choice.pinned else 'default'}),"
            f" which bundles DuckDB {choice.duckdb_version}"
            + (f"; MotherDuck supports up to {supported}" if supported else "")
        )
        self.binary = choice.binary
        self.conn.execute(
            "update runs set dbt_version = %s, duckdb_version = %s where id = %s",
            (choice.dbt_version, choice.duckdb_version, self.run["id"]),
        )

    def prepare_account(self) -> None:
        """dbt connects to the target and attaches everything at start-up, so they have to exist first. This only
        adds: an empty target database, or a share that was shared but not attached."""
        if self.prepared:
            return
        self.prepared = True
        assert self.token is not None
        env, run = self.env, self.run
        attachments = self.worker._run_attachments(self.conn, run, env)
        for note in self.worker.prepare_account(
            self.token, env["target_database"], attachments, self.worker.settings.work_dir
        ):
            self.log.write(f"{note} for {env['username']} ({env['connection_name']})")
            if run["database_override"] and note == f"{CREATED}{run['database_override']}":
                # Remember it, so cleanup drops this database and never one it didn't make.
                self.conn.execute(
                    "insert into pull_request_databases (project_id, pr_number, environment_id, name)"
                    " values (%s, %s, %s, %s) on conflict do nothing",
                    (env["project_id"], run["pr_number"], env["id"], run["database_override"]),
                )

    def open_project(self, checkout: Path) -> None:
        self.project_dir = (checkout / self.project["dbt_project_dir"]).resolve()
        if not self.project_dir.is_relative_to(checkout.resolve()):
            raise RunError("The dbt project directory must be inside the repository.")
        self.profile = profiles.profile_name(self.project_dir)
        # Developers' downloaded profiles are named to match.
        local.record_profile(self.conn, self.env["project_id"], self.profile)

    def move_to(self, checkout: Path) -> None:
        """Carry on from another commit's checkout. Packages are installed again unless a step is still to do it."""
        self.open_project(checkout)
        if not self.started:
            return
        self.base[1] = str(self.project_dir)
        self.state_args = self.worker._state_args(self.conn, self.run, self.log)
        if not any((self.project_dir / name).is_file() for name in steps.PACKAGE_FILES):
            return
        self.log.write("Installing the project's packages again.")
        exit_code, cancelled = process.run(
            [str(self.binary), "deps", *self.base],
            cwd=self.project_dir,
            env=self.child_env,
            log=self.log,
            should_cancel=self.should_cancel,
        )
        if cancelled:
            raise Cancelled()
        if exit_code != 0:
            raise RunError("dbt deps failed.")

    def should_cancel(self) -> bool:
        return self.heartbeat.cancel_requested.is_set() or self.worker.stopping.is_set()

    def start(self, online: bool) -> None:
        """Write the profile and settle what the steps defer to, just before the first of them."""
        self.started = True
        counted = self.conn.execute(
            "select count(*) as n from run_steps where run_id = %s and kind = 'dbt' and from_run_id is null",
            (self.run["id"],),
        ).fetchone()
        self.expected = counted["n"] if counted else 0
        profiles_dir = self.write_profile()
        self.base = [
            "--project-dir",
            str(self.project_dir),
            "--profiles-dir",
            str(profiles_dir),
            "--target",
            self.env["dbt_target"],
        ]
        self.state_args = self.worker._state_args(self.conn, self.run, self.log)
        self.child_env = self.worker._child_env(self.run_dir, self.token if online else None)
        self.online = online

    def write_profile(self) -> Path:
        """Write what the run's steps read and where they build. Returns its directory."""
        profiles_dir = self.run_dir / "profiles"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        attachments = self.worker._run_attachments(self.conn, self.run, self.env)
        (profiles_dir / "profiles.yml").write_text(profiles.render(self.profile, self.env, attachments))
        return profiles_dir

    def retry(self, step: dict[str, Any], sha: str) -> Path | None:
        """The step's results in the run it picks up from, when dbt retry can finish it: nothing it built can have
        changed since. Otherwise the whole step runs."""
        if step.get("retry_run_id") is None:
            return None
        same = self.conn.execute(
            "select x.number, x.landed_until from runs x join environments e on e.id = x.environment_id"
            " where x.id = %s and x.git_sha = %s and e.updated_at < x.started_at"
            " and not exists (select 1 from run_flight_runs w join run_steps s on s.run_id = w.run_id"
            "   and s.position = w.step where w.run_id = %s and s.from_run_id is null)",
            (step["retry_run_id"], sha, self.run["id"]),
        ).fetchone()
        kept = artifacts.run_artifacts_dir(self.worker.settings.artifacts_dir, step["retry_run_id"])
        if same is None or not artifacts.unfinished(kept, step["retry_step"]):
            return None
        # What it built hasn't got what has landed since.
        self.conn.execute(
            "update runs set landed_until = %s where id = %s", (same["landed_until"], self.run["id"])
        )
        self.log.write(f"Running only what failed or was skipped in run #{same['number']}.")
        return kept

    def run_step(
        self, position: int, args: list[str], retry: tuple[Path, int] | None = None
    ) -> tuple[str, int, str | None]:
        """Run one dbt command, or finish it from `retry`, the artifacts and step of a run where it failed. Returns the step's status, its exit code and an error when something stopped it."""
        conn, run_id = self.conn, self.run["id"]
        # Retried, it needs no state: its nodes are chosen, and what they read is where it builds. --state would also
        # have dbt look for the results there.
        state_args = self.state_args if args[0] in steps.DEFERRABLE and not retry else []
        command = ["retry"] if retry else args
        # Our flags go last, so they work after nested commands like `source freshness`.
        argv = [str(self.binary), *command, *self.base, *state_args]
        self.log.write("$ " + shown_command(command, self.env["dbt_target"], state_args))
        target = self.project_dir / "target"
        (target / "run_results.json").unlink(missing_ok=True)
        if retry:
            kept_dir, step = retry
            target.mkdir(exist_ok=True)
            shutil.copy2(kept_dir / "manifest.json", target / "manifest.json")
            shutil.copy2(kept_dir / "steps" / str(step) / "run_results.json", target / "run_results.json")
        # dbt also writes its log as JSON lines, one folder per step, so results show as nodes finish.
        # Set by environment, not flags, so a command that doesn't take them still runs. No size limit: dbt
        # would start a new file every 10 MB, and the feed would lose its place.
        step_logs = self.run_dir / "dbt-logs" / str(position)
        feed = artifacts.NodeFeed(conn, run_id, position, step_logs / "dbt.log")
        exit_code, cancelled = process.run(
            argv,
            cwd=self.project_dir,
            env={
                **self.child_env,
                "DBT_LOG_PATH": str(step_logs),
                "DBT_LOG_FORMAT_FILE": "json",
                "DBT_LOG_FILE_MAX_BYTES": "0",
            },
            log=self.log,
            should_cancel=self.should_cancel,
            on_tick=feed.poll,
        )
        feed.poll(final=True)
        error = None
        if not cancelled and (killed := process.killed_message(exit_code)):
            self.log.write(killed)
            error = killed
        queries = steps.queries(args)
        kept = artifacts.collect(self.project_dir / "target", self.dest, step=position, project=not queries)
        if kept:
            self.log.write(kept_summary(kept))
        self.kept_manifest = self.kept_manifest or ("manifest.json" in kept and not queries)
        artifacts.load_results(
            conn,
            run_id,
            self.dest / "steps" / str(position) / "run_results.json",
            position,
            manifest=self.dest / "manifest.json",
        )
        self.count_built_rows(position)
        status = "cancelled" if cancelled else {0: "success", 1: "failed"}.get(exit_code, "error")
        self.ran.append((args[0], status == "success"))
        return status, exit_code, error

    def count_built_rows(self, position: int) -> None:
        """Record how many rows each table the step built has. dbt's DuckDB adapter reports none for a model it
        builds, so they're counted in MotherDuck. Views aren't: counting one runs it."""
        if not (self.online and self.token):
            return
        built = self.conn.execute(
            "select unique_id, detail->>'relation' as relation from run_nodes"
            " where run_id = %s and step = %s and status = 'success'"
            " and resource_type in ('model', 'seed', 'snapshot') and detail ? 'relation'"
            " and coalesce(detail->>'materialized', '') not in ('view', 'ephemeral')",
            (self.run["id"], position),
        ).fetchall()
        if not built:
            return
        try:
            counts = self.worker.count_rows(
                self.token, sorted({b["relation"] for b in built}), self.worker.settings.work_dir
            )
        except RunError as e:
            self.log.write(f"Couldn't count the rows in the tables this step built: {e}")
            return
        with self.conn.cursor() as cur:
            cur.executemany(
                "update run_nodes set detail = jsonb_set(detail, '{rows}', to_jsonb(%s::bigint))"
                " where run_id = %s and step = %s and unique_id = %s",
                [
                    (counts[b["relation"]], self.run["id"], position, b["unique_id"])
                    for b in built
                    if b["relation"] in counts
                ],
            )


class Worker:
    def __init__(self, settings: Settings, name: str | None = None, release_lookup=git.github_release_tag):
        self.settings = settings
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.release_lookup = release_lookup
        self.heartbeat_seconds = 10.0
        # How often a deploy or check waiting on flight runs reads them.
        self.flight_poll_seconds = 10.0
        # Swappable so tests don't reach MotherDuck.
        self.prepare_account = prepare_account
        self.drop_pr_schemas = drop_pr_schemas
        self.drop_pr_database = drop_pr_database
        self.read_account = read_account
        self.check_account = check_account
        self.read_relations = read_relations
        self.count_rows = count_rows
        self.run_statements = run_statements
        self.share_url = share_url
        self.run_diff = data_diff.run_diff
        self.run_save = data_diff.run_save
        self.read_diff_page = diff_query_work.read_page
        self.copy_history = history_work.copy_batch
        self.send_push = push.web_push_send
        self.flight_api = flight_api.open_api
        self.guide_api = guide_api.open_api
        self.dive_api = dive_api.open_api
        self.mint_read_token = semantic_work.mint_read_token
        self.sync_semantic_share = sync_semantic_share
        self.attach_semantic_share = attach_share
        # When each environment's flight runs were last read (a Unix time), so idle ones are read only as often as
        # they ask, and when each connection's flights that moved away were.
        self.flights_checked: dict[int, float] = {}
        self.left_behind_checked: dict[int, float] = {}
        # The worker does one thing at a time, except that a run waiting on flights lets others go ahead: such runs
        # each have a thread.
        self.turn = places.Turn()
        self.stopping = threading.Event()
        self.beside: list[threading.Thread] = []
        # The runs that aren't having the worker's turn.
        self.paused: set[int] = set()
        self.github_transport = github.urllib_transport
        self._github_app: tuple[tuple[str, bytes], github.GitHubApp] | None = None
        # When to next look for webhook deliveries that didn't arrive (a monotonic time). Not at once: after an
        # update, the web app may not be back yet.
        self.redeliver_at = time.monotonic() + REDELIVER_FIRST

    def connect(self, autocommit: bool = True) -> Conn:
        return Conn.connect(self.settings.database_url, autocommit=autocommit, row_factory=dict_row)

    # The queue

    def reap_stale(self, conn: Conn) -> None:
        """Fail runs and tasks whose worker stopped sending heartbeats."""
        for row in conn.execute(
            "update runs set status = 'error', finished_at = now(),"
            " error = 'The worker running this stopped responding.'"
            f" where status = 'running' and heartbeat_at < now() - interval '{STALE_AFTER}' returning id"
        ).fetchall():
            log.warning("Run %s marked as errored: its worker stopped responding", row["id"])
            places.leave(conn, "runs", row["id"])
            self._settle_steps(conn, row["id"], "error")
            self._alert(conn, row["id"])
        for row in conn.execute(
            "update tasks set status = 'error', finished_at = now(),"
            " error = 'The worker running this stopped responding.'"
            f" where status = 'running' and heartbeat_at < now() - interval '{STALE_AFTER}' returning id"
        ).fetchall():
            log.warning("Task %s marked as errored: its worker stopped responding", row["id"])
            places.leave(conn, "tasks", row["id"])
        # Any place kept by something that has finished, so it can't hold up the queue.
        conn.execute(
            "delete from queue_places p where"
            " exists (select 1 from runs r where r.id = p.run_id and r.status not in ('queued', 'running'))"
            " or exists (select 1 from tasks t where t.id = p.task_id and t.status not in ('queued', 'running'))"
        )
        # A pull request's run that was cancelled or stopped leaves the flight runs it was waiting on unrecorded.
        conn.execute(
            "update pull_request_flight_runs x set status = 'cancelled', ended_at = now() from runs r"
            " where r.id = x.run_id and x.status = 'running' and r.status not in ('queued', 'running')"
        )

    def claim(self, conn: Conn) -> tuple[str, dict[str, Any]] | None:
        """Mark the longest-waiting run or task running, as ("runs" or "tasks", its row), if one can start: nothing is
        in the queues its first step writes to (see `places`), which it then holds. Runs of one job take turns, so
        what a newer commit ships never goes first."""
        try:
            with conn.transaction():
                places.lock(conn)
                free = (
                    "not exists (select 1 from queue_places p where p.environment_id = q.environment_id"
                    " and p.queue = any({0}))"
                )
                next_up = conn.execute(
                    # An update is waiting for running runs to finish.
                    "select * from ("
                    f"  select 'runs' as source, q.id, q.queued_at, {places.RUN_QUEUES} as queues from runs q"
                    f"  where q.status = 'queued' and {free.format('(' + places.RUN_QUEUES + ')')}"
                    "   and not exists (select 1 from runs x where x.job_id = q.job_id and x.status = 'running'"
                    "     and x.pr_number is not distinct from q.pr_number)"
                    # Two jobs that run one pull request's flights share its clone.
                    "   and (q.pr_number is null or not exists (select 1 from runs x where x.status = 'running'"
                    "     and x.environment_id = q.environment_id and x.pr_number = q.pr_number"
                    "     and exists (select 1 from run_steps s where s.run_id = x.id and s.kind = 'run_flights')"
                    "     and exists (select 1 from run_steps s where s.run_id = q.id and s.kind = 'run_flights')))"
                    "  union all"
                    f"  select 'tasks', q.id, q.queued_at, {places.TASK_QUEUES} from tasks q"
                    f"  where q.status = 'queued' and {free.format('(' + places.TASK_QUEUES + ')')}"
                    # A pull request's run that's still stopping may be loading what its cleanup drops.
                    "   and (q.kind <> 'cleanup' or not exists (select 1 from runs x where x.status = 'running'"
                    "     and x.environment_id = q.environment_id and x.pr_number = q.pr_number))"
                    ") n where (select runs_paused_at from instance) is null"
                    " order by queued_at, source, id limit 1"
                ).fetchone()
                if next_up is None:
                    return None
                source = "tasks" if next_up["source"] == "tasks" else "runs"
                row = conn.execute(
                    f"update {source} set status = 'running', started_at = now(), heartbeat_at = now(), worker = %s"
                    " where id = %s and status = 'queued' returning *",
                    (self.name, next_up["id"]),
                ).fetchone()
                if row is None:
                    return None
                places.hold(conn, source, row, next_up["queues"])
                return source, row
        except errors.UniqueViolation:
            # Another worker took a place in the same queue first.
            return None

    def run_once(self, beside: bool = False) -> bool:
        """Claim and execute one run or task. Returns False if nothing could be claimed. With `beside`, a run that
        waits on flights goes on a thread of its own, so this returns once it's started."""
        if not self.turn.try_take():
            return False
        handed_on = False
        try:
            with self.connect() as conn:
                self.reap_stale(conn)
                claimed = self.claim(conn)
                if claimed is None:
                    return False
                source, row = claimed
                if source == "tasks":
                    log.info("Task %s in environment %s", row["id"], row["environment_id"])
                    try:
                        self.execute_task(conn, row)
                    finally:
                        places.leave(conn, "tasks", row["id"])
                    return True
                log.info("Run %s in environment %s", row["id"], row["environment_id"])
                if (
                    beside
                    and conn.execute(
                        "select 1 from run_steps where run_id = %s and kind = 'run_flights' and from_run_id is null"
                        " limit 1",
                        (row["id"],),
                    ).fetchone()
                ):
                    thread = threading.Thread(
                        target=self._execute_beside, args=(row,), name=f"run-{row['id']}", daemon=True
                    )
                    self.beside.append(thread)
                    handed_on = True
                    thread.start()
                    return True
                handed_on = True
                self._execute_run(conn, row)
                return True
        finally:
            if not handed_on:
                self.turn.give_up()

    def _execute_run(self, conn: Conn, run: dict[str, Any]) -> None:
        """Execute a run and give up whatever it still holds, the worker's turn included."""
        try:
            self.execute(conn, run)
        finally:
            places.leave(conn, "runs", run["id"])
            if run["id"] not in self.paused:
                self.turn.give_up()
            self.paused.discard(run["id"])

    def _execute_beside(self, run: dict[str, Any]) -> None:
        try:
            with self.connect() as conn:
                self._execute_run(conn, run)
                # Something else may have been waiting for this worker.
                conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
        except KeyboardInterrupt:
            pass  # The worker is stopping, and the run says so.
        except Exception:
            log.exception("Run %s's thread stopped", run["id"])

    def stop_beside(self) -> None:
        """The worker is stopping: have the runs waiting on flights record that they stopped."""
        self.stopping.set()
        until = time.monotonic() + STOP_SECONDS
        for thread in self.beside:
            thread.join(max(0.0, until - time.monotonic()))

    def check_stopping(self) -> None:
        """Stop a run on a thread of its own as the worker stops, the way a signal stops one that isn't."""
        if self.stopping.is_set():
            raise KeyboardInterrupt()

    def run_forever(self) -> None:
        try:
            self._serve()
        finally:
            self.stop_beside()

    def _serve(self) -> None:
        log.info("Worker %s waiting for runs", self.name)
        # Pages of saved data diffs only read a table, so they're answered beside the runs, never behind one.
        threading.Thread(target=diff_query_work.serve, args=(self,), name="diff-queries", daemon=True).start()
        # dbt downloads are large, so they happen beside the runs too.
        threading.Thread(target=dbt_install.serve, args=(self,), name="dbt-installs", daemon=True).start()
        # Validate buttons are answered in seconds, whatever the runs are doing.
        threading.Thread(target=check_work.serve, args=(self,), name="checks", daemon=True).start()
        # A flight run someone is watching updates as it goes.
        threading.Thread(target=flight_live.serve, args=(self,), name="flight-runs", daemon=True).start()
        # An update restarts the worker, so this is when docs in an older format turn up.
        try:
            with self.connect() as conn:
                docs_site.refresh_unreadable(conn, self.settings.artifacts_dir)
        except Exception:
            log.exception("Looking for docs that need rebuilding failed; they can be refreshed by hand")
        with self.connect() as listener:
            listener.execute(f"listen {runs.NOTIFY_CHANNEL}")
            while True:
                db.check_schema(listener)
                # GitHub webhooks, runs, alert email and job webhooks are handled separately, so a failure in one never holds up the rest.
                try:
                    self.process_webhooks()
                except Exception:
                    log.exception("Handling GitHub webhooks failed; retrying shortly")
                try:
                    self.redeliver_webhooks()
                except Exception:
                    log.exception("Looking for GitHub webhooks that didn't arrive failed; retrying later")
                try:
                    while True:
                        self.beside = [t for t in self.beside if t.is_alive()]
                        if len(self.beside) >= MOST_BESIDE or not self.run_once(beside=True):
                            break
                except Exception:
                    log.exception("Running queued runs failed; retrying shortly")
                    time.sleep(5)
                try:
                    self.process_reconcile()
                except Exception:
                    log.exception("Reconciling with MotherDuck failed; retrying shortly")
                try:
                    flight_work.follow(self)
                except Exception:
                    log.exception("Following flight runs failed; retrying shortly")
                try:
                    flight_work.follow_left_behind(self)
                except Exception:
                    log.exception("Settling flights that moved failed; retrying shortly")
                try:
                    semantic_work.maintain(self)
                except Exception:
                    log.exception("Keeping the semantic layer ready failed; retrying shortly")
                try:
                    self.deliver_alerts()
                except Exception:
                    log.exception("Delivering alert email failed; retrying shortly")
                try:
                    self.deliver_invites()
                except Exception:
                    log.exception("Delivering invite email failed; retrying shortly")
                try:
                    self.follow_host_change()
                except Exception:
                    log.exception("Following the move to a new host name failed; retrying shortly")
                try:
                    self.deliver_pushes()
                except Exception:
                    log.exception("Sending push notifications failed; retrying shortly")
                try:
                    self.deliver_webhooks()
                except Exception:
                    log.exception("Calling job webhooks failed; retrying shortly")
                try:
                    history_work.copy_pending(self)
                except Exception:
                    log.exception("Copying run history to MotherDuck failed; retrying shortly")
                # Wake on a notification, or poll every few seconds in case one was missed.
                for _ in listener.notifies(timeout=5.0, stop_after=1):
                    pass

    # GitHub

    def github_config(self, conn: Conn) -> webhooks.GitHubConfig:
        """Open the webhook secret and the app's key, and build the client that signs in as the app."""
        row = conn.execute(
            "select i.github_app_id, k.sealed as key_sealed, w.sealed as webhook_sealed from instance i"
            " left join secrets k on k.id = i.github_key_secret_id"
            " left join secrets w on w.id = i.github_webhook_secret_id"
        ).fetchone()
        assert row is not None
        base_url = self.settings.base_url
        private = self.settings.secrets_private_key
        if not private:
            log.warning("The worker has no DUCKBUILD_SECRETS_PRIVATE_KEY, so it can't open GitHub secrets.")
            return webhooks.GitHubConfig(None, None, base_url)
        try:
            secret = (
                sealing.open_sealed(private, bytes(row["webhook_sealed"])) if row["webhook_sealed"] else None
            )
            if not (row["github_app_id"] and row["key_sealed"]):
                return webhooks.GitHubConfig(secret, None, base_url)
            identity = (row["github_app_id"], bytes(row["key_sealed"]))
            if self._github_app is None or self._github_app[0] != identity:
                # One client for as long as the settings stay the same, so installation tokens are reused.
                pem = sealing.open_sealed(private, identity[1])
                app = github.GitHubApp(
                    self.settings.github_api_url, identity[0], pem, transport=self.github_transport
                )
                self._github_app = (identity, app)
            return webhooks.GitHubConfig(secret, self._github_app[1], base_url)
        except Exception:
            log.warning("The GitHub secrets couldn't be opened. Was the key pair changed? Set them again.")
            return webhooks.GitHubConfig(None, None, base_url)

    def process_webhooks(self) -> int:
        with self.connect() as conn:
            webhooks.prune(conn)
            return webhooks.process(conn, self.github_config)

    def redeliver_webhooks(self) -> int:
        """Every few minutes, have GitHub send again the deliveries that didn't reach the web app."""
        if time.monotonic() < self.redeliver_at:
            return 0
        self.redeliver_at = time.monotonic() + REDELIVER_EVERY
        with self.connect() as conn:
            app = self.github_config(conn).app
            if app is None:
                return 0
            return webhooks.redeliver_missed(conn, app, self.settings.rp_id, datetime.now(UTC))

    def _repo_token(self, conn: Conn, repo_url: str, log_writer: process.RunLog) -> str | None:
        """A GitHub App token for reading the repository, so a private one works. None means go without.

        Only github.com over HTTPS gets one. If the app isn't set up, or isn't installed on the repository,
        the run carries on without credentials, which is enough for a public repository.
        """
        repo = github.repo_full_name(repo_url)
        app = self.github_config(conn).app
        if app is None or repo is None or not git.is_github_https(repo_url):
            return None
        try:
            return app.installation_token(app.repo_installation(repo))
        except github.GitHubError as e:
            log_writer.write(
                f"Couldn't sign in as the GitHub App to read the repository ({e}); trying without."
            )
            return None

    def _report_ci(self, conn: Conn, run_id: int, event: str) -> None:
        """Tell GitHub a pull request run started or finished. Never allowed to fail the run."""
        try:
            row = conn.execute(
                "select p.id, p.repo_url from runs r join projects p on p.id = r.project_id where r.id = %s",
                (run_id,),
            ).fetchone()
            repo = github.repo_full_name(row["repo_url"] if row else None)
            app = self.github_config(conn).app
            if app is not None and repo is not None and row is not None:
                getattr(ci.Reporter(conn, app, row["id"], repo, self.settings.base_url), event)(run_id)
        except Exception:
            log.exception("Couldn't report run %s to GitHub", run_id)

    # A run

    def execute(self, conn: Conn, run: dict[str, Any]) -> None:
        if run["kind"] == "flights_check":
            flight_work.check(self, conn, run)
            return
        if run["kind"] == "diff_save":
            self.execute_diff_save(conn, run)
            return
        run_dir = self.settings.work_dir / "runs" / str(run["id"])
        token: str | None = None
        log_writer = process.RunLog(conn, run["id"])
        heartbeat = process.Heartbeat(self.connect, run["id"], self.heartbeat_seconds)
        heartbeat.start()
        try:
            if run["pr_number"] is not None:
                self._report_ci(conn, run["id"], "started")
            env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
            assert env is not None
            # A pull request builds into a database or schemas of its own, never the environment's.
            if run["database_override"]:
                env = {**env, "target_database": run["database_override"]}
            if run["schema_override"]:
                env = {**env, "dbt_schema": run["schema_override"]}
            project = conn.execute(
                "select name, repo_url, dbt_project_dir, pages_dir from projects where id = %s",
                (env["project_id"],),
            ).fetchone()
            assert project is not None
            run_steps = conn.execute(
                "select position, kind, args, retry_run_id, retry_step from run_steps"
                " where run_id = %s and from_run_id is null"
                " order by position",
                (run["id"],),
            ).fetchall()
            done = conn.execute(
                "select s.kind, s.args, s.status::text as status, x.number, x.git_sha from run_steps s"
                " join runs x on x.id = s.from_run_id where s.run_id = %s order by s.position",
                (run["id"],),
            ).fetchall()
            if done:
                numbers = landings.names([f"#{n}" for n in dict.fromkeys(s["number"] for s in done)])
                log_writer.write(
                    f"Picking up at step {len(done) + 1}. What comes before it finished in run {numbers}."
                )
            shipping = any(step["kind"] != steps.DBT for step in run_steps)
            if run["pr_number"] is not None and any(
                step["kind"] == steps.DEPLOY_FLIGHTS for step in run_steps
            ):
                # It would ship a branch nobody has merged. Its guides and dives are published only as previews.
                raise RunError("A pull request's run can't deploy flights.")
            dbt_steps = [step for step in run_steps if step["kind"] == steps.DBT]
            online = any(step["args"][0] not in steps.OFFLINE for step in dbt_steps)
            builder = DbtSteps(self, conn, run, env, project, run_dir, log_writer, heartbeat)
            builder.carried = [
                s["args"][0] for s in done if s["kind"] == steps.DBT and s["status"] == "success"
            ]
            place = places.Places(self, conn, run, heartbeat, log_writer)
            if dbt_steps:
                # First of all, so a dbt that can't run stops the run before it ships anything.
                builder.choose(online)
            if online or shipping:
                token = self._open_token(env)
                log_writer.secrets.append(token)
                builder.token = token
            if online and run_steps[0]["kind"] == steps.DBT:
                builder.prepare_account()
            source: Checkout | None = None
            if run["pr_number"] is not None or any(step["kind"] != steps.RUN_FLIGHTS for step in run_steps):
                # Flights run as they were deployed, so a run of nothing else needs nothing from the repository. A
                # pull request's run as it has them.
                source = Checkout(*self._checkout(conn, run, env, project, log_writer, run_dir))
                self._deployment_started(conn, run["id"], log_writer)
            if dbt_steps:
                assert source is not None
                builder.open_project(source.path)
                run_steps = self._with_deps(conn, run["id"], run_steps, builder.project_dir)
            status, exit_code = "success", 0
            error: str | None = None
            flights_ran = False
            last_dbt = max((s["position"] for s in run_steps if s["kind"] == steps.DBT), default=None)
            settled = False

            def settle_build() -> None:
                """Once there's no more dbt to run, and while nothing else can build there: compare what a pull
                request built, rebuild the docs, and record what others can defer to."""
                nonlocal settled
                if settled or source is None:
                    return
                settled = True
                if run["pr_number"] is not None and status in ("success", "failed") and token:
                    # Before the run finishes, so the check run and the comment can say what changed.
                    self._data_diff(conn, run, env, token, builder.dest, log_writer, heartbeat)
                if builder.kept_manifest and status != "cancelled":
                    # The environment's docs (a pull request's preview, for its runs), from this run's manifest and
                    # the pages in its checkout.
                    docs_site.publish(
                        conn,
                        self.settings.artifacts_dir,
                        run_id=run["id"],
                        pr_number=run["pr_number"],
                        env=env,
                        project=project,
                        checkout=source.path,
                        manifest_path=builder.dest / "manifest.json",
                        git_sha=source.sha,
                        git_ref=source.ref,
                        write_log=log_writer.write,
                    )
                if (
                    # Whatever came of the steps that aren't dbt's: a guide that couldn't be published changes no
                    # model.
                    builder.built
                    # A pull request's build is a preview: it must never become what others defer to.
                    and run["pr_number"] is None
                    and builder.kept_manifest
                ):
                    if any(
                        s["kind"] == steps.DBT and s["args"][0] in steps.STATE and s["git_sha"] != source.sha
                        for s in done
                    ):
                        # Its manifest would say those models are as this commit has them.
                        log_writer.write(
                            "Part of this build is from an earlier commit, so later runs still compare with the build"
                            " before it."
                        )
                        return
                    # Unless the environment has been pointed elsewhere since, where none of this is.
                    conn.execute(
                        "insert into environment_state (environment_id, run_id, git_sha)"
                        " select e.id, %s, %s from environments e join connections c on c.id = e.connection_id"
                        " where e.id = %s and c.username = %s and e.connection_id = %s and e.target_database = %s"
                        " and e.dbt_schema is not distinct from %s and e.dbt_target is not distinct from %s"
                        " on conflict (environment_id) do update"
                        " set run_id = excluded.run_id, git_sha = excluded.git_sha, updated_at = now()",
                        (
                            run["id"],
                            source.sha,
                            env["id"],
                            env["username"],
                            env["connection_id"],
                            env["target_database"],
                            env["dbt_schema"],
                            env["dbt_target"],
                        ),
                    )

            for step in run_steps:
                if heartbeat.cancel_requested.is_set():
                    status = "cancelled"
                    break
                self.check_stopping()
                if place.enter(places.QUEUE_OF.get(step["kind"])) or flights_ran:
                    flights_ran = False
                    if source is not None and (newer := self._newer_commit(conn, run, source)):
                        source = self._move_on(conn, run, project, source, newer, run_dir, log_writer)
                        if dbt_steps:
                            builder.move_to(source.path)
                if step["kind"] == steps.DBT:
                    if not builder.started:
                        # What comes before a build may have made what it reads, so this waits until now.
                        if online and token:
                            builder.prepare_account()
                        builder.start(online)
                        if not self._narrow(conn, run, env, run_steps, log_writer):
                            builder.nothing_to_build = True
                    if builder.nothing_to_build:
                        conn.execute(
                            "update run_steps set status = 'skipped' where run_id = %s and position = %s",
                            (run["id"], step["position"]),
                        )
                        continue
                position = step["position"]
                conn.execute(
                    "update run_steps set status = 'running', started_at = now() where run_id = %s and position = %s",
                    (run["id"], position),
                )
                log_writer.write(
                    f"Step {position} of {len(done) + len(run_steps)}"
                    + (
                        " (installs the project's packages; every run does this first)"
                        if step.get("automatic")
                        else ""
                        if step["kind"] == steps.DBT
                        else f": {steps.LABELS[step['kind']]}"
                    )
                )
                if step["kind"] == steps.DBT:
                    assert source is not None
                    kept = builder.retry(step, source.sha)
                    step_status, exit_code, error = builder.run_step(
                        position, step["args"], (kept, step["retry_step"]) if kept else None
                    )
                    self.check_stopping()
                else:
                    assert token is not None
                    step_status, error = self._ship(
                        conn, run, env, step, source, token, heartbeat, log_writer
                    )
                    exit_code = 0 if step_status == "success" else 1
                    flights_ran = flights_ran or step["kind"] == steps.RUN_FLIGHTS
                    if run.get("raw_clone") and builder.started:
                        builder.write_profile()
                conn.execute(
                    "update run_steps set status = %s, exit_code = %s, finished_at = now()"
                    " where run_id = %s and position = %s",
                    (step_status, exit_code, run["id"], position),
                )
                if (
                    step_status == "failed"
                    and step["kind"] == steps.RUN_FLIGHTS
                    and steps.goes_on(steps.record(steps.run_line(step["kind"], step["args"])))
                ):
                    # The run still ends as failed, with what the other flights loaded built.
                    status = "failed"
                    continue
                if step_status != "success":
                    status = step_status
                    break
                if position == last_dbt:
                    settle_build()

            settle_build()
            if status == "failed":
                # A flight that failed on the way isn't undone by the last step's success.
                exit_code = exit_code or 1
            self._settle_steps(conn, run["id"], status)
            self._finish(conn, run["id"], status, exit_code=exit_code, error=error)
        except Cancelled:
            log_writer.write("Cancelled.")
            self._settle_steps(conn, run["id"], "cancelled")
            self._finish(conn, run["id"], "cancelled")
        except KeyboardInterrupt:
            log_writer.write("Run stopped: the worker was shut down.")
            self._settle_steps(conn, run["id"], "error")
            self._finish(conn, run["id"], "error", error="The worker was shut down during this run.")
            raise
        except Blocked as e:
            log_writer.write(f"Run blocked before dbt started: {e}")
            self._settle_steps(conn, run["id"], "blocked")
            self._finish(conn, run["id"], "blocked", error=str(e))
            log_writer.write(self._plan_fix(conn, run))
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

    def _data_diff(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        token: str,
        dest: Path,
        log_writer: process.RunLog,
        heartbeat: process.Heartbeat,
    ) -> None:
        """Compare the raw tables a pull request's flights loaded with the environment's, and each model its run built
        with the run it deferred to, and store the report.

        Never fails the run: a diff that can't be made is stored as an error with the reason.
        """
        run_id = run["id"]
        try:
            row = conn.execute(
                "select r.defer_run_id, r.started_at, j.diff_samples, j.diff_skip_time_columns from runs r left join jobs j on j.id = r.job_id"
                " where r.id = %s",
                (run_id,),
            ).fetchone()
            base_run_id = row["defer_run_id"] if row else None
            head = data_diff.load_manifest(dest / "manifest.json")
            raw = self._raw_tables(conn, run, env, head, log_writer)
            to_compare: list[dict[str, Any]] = []
            others: list[dict[str, Any]] = []
            note = None
            if base_run_id is None:
                note = f"No data diff: {env['name']} has no successful build to compare with."
            else:
                base = data_diff.load_manifest(
                    artifacts.run_artifacts_dir(self.settings.artifacts_dir, base_run_id) / "manifest.json"
                )
                if head is None or base is None:
                    which = "this run's" if head is None else f"run {base_run_id}'s"
                    note = f"No data diff: {which} manifest couldn't be read."
                else:
                    built = [
                        r["unique_id"]
                        for r in conn.execute(
                            "select distinct unique_id from run_nodes where run_id = %s and status = 'success'"
                            " and resource_type in ('model', 'seed', 'snapshot')",
                            (run_id,),
                        ).fetchall()
                    ]
                    to_compare, others = data_diff.plan(head, base, built)
            if note and not raw:
                diffs.store(conn, run_id, "skipped", base_run_id=base_run_id, note=note)
                return
            samples = row["diff_samples"] if row and row["diff_samples"] is not None else data_diff.SAMPLES
            to_compare = [{**e, "sample_rows": samples} for e in [*raw, *to_compare]]
            if row and row["diff_skip_time_columns"]:
                head_built = (row["started_at"], datetime.now(UTC))
                built_at = (
                    self._built_at(conn, base_run_id, [e["unique_id"] for e in to_compare])
                    if base_run_id
                    else {}
                )
                for e in to_compare:
                    e["skip_time_columns"] = True
                    if base_built := built_at.get(e["unique_id"]):
                        e["days_between"] = data_diff.days_between(base_built, head_built)
            models = len(to_compare) - len(raw)
            if raw:
                log_writer.write(
                    f"Comparing {len(raw)} raw table{'s' if len(raw) != 1 else ''} with {env['raw_database']}"
                )
            if models:
                log_writer.write(
                    f"Comparing {models} model{'s' if models != 1 else ''} with run {base_run_id}"
                )
            compared = self.run_diff(
                token,
                to_compare,
                self.settings.work_dir,
                heartbeat.cancel_requested.is_set,
                self._diff_reads(conn, run, env),
            )
            diffs.store(
                conn, run_id, "compared", base_run_id=base_run_id, models=compared + others, note=note
            )
            stored = diffs.load(conn, run_id)
            if stored is not None:
                log_writer.write(f"Data diff: {diffs.headline(stored)}")
        except RunError as e:
            log_writer.write(f"No data diff: {e}")
            diffs.store(conn, run_id, "error", note=str(e)[:500])
        except Exception as e:
            log.exception("The data diff of run %s failed unexpectedly", run_id)
            log_writer.write("No data diff: an internal error; see the worker log.")
            diffs.store(conn, run_id, "error", note=f"Internal error: {type(e).__name__}")

    def _raw_tables(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        manifest: dict[str, Any] | None,
        log_writer: process.RunLog,
    ) -> list[dict[str, Any]]:
        """The raw tables to compare: those the flights that loaded the run's clone say they loaded."""
        if not run.get("raw_clone"):
            return []
        rows = flight_work.clone_runs(conn, run)
        if unknown := [r["name"] for r in rows if r["wrote"] is None]:
            log_writer.write(
                f"Couldn't tell which tables {landings.names(unknown)} loaded, so they aren't in the data diff."
            )
        tables = sorted({t for r in rows for t in set(r["wrote"] or []) - set(r["empty"] or [])})
        return data_diff.raw_entries(
            manifest, tables, env["raw_database"], env["source_name"], run["raw_clone"]
        )

    def _diff_reads(self, conn: Conn, run: dict[str, Any], env: dict[str, Any]) -> data_diff.Reads:
        """What a data diff attaches: what the environment's builds do, and with a clone, what the run's did."""
        reads = data_diff.Reads(self._run_attachments(conn, {**run, "raw_clone": None}, env))
        if run.get("raw_clone") and (run["database_override"] or run["schema_override"]):
            reads.built = self._run_attachments(conn, run, env)
            reads.copies = data_diff.save_location(
                run["database_override"], run["schema_override"], env["target_database"]
            )
        return reads

    def _built_at(
        self, conn: Conn, base_run_id: int, unique_ids: list[str]
    ) -> dict[str, tuple[datetime, datetime]]:
        """When the environment a run deferred to last built each model: its run's start and end.

        That can be well before the run deferred to, which may have built only what changed.
        """
        return {
            r["unique_id"]: (r["started_at"], r["finished_at"])
            for r in conn.execute(
                "select distinct on (n.unique_id) n.unique_id, r.started_at, r.finished_at"
                " from run_nodes n join runs r on r.id = n.run_id"
                " where r.environment_id = (select environment_id from runs where id = %s)"
                " and r.kind = 'job' and r.pr_number is null and n.status = 'success'"
                " and r.started_at is not null and r.finished_at is not null and n.unique_id = any(%s)"
                " order by n.unique_id, r.finished_at desc",
                (base_run_id, unique_ids),
            ).fetchall()
        }

    def _checkout(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        project: dict[str, Any],
        log_writer: process.RunLog,
        run_dir: Path,
        *,
        table: str = "runs",
    ) -> tuple[str, str, Path]:
        """Export the commit a run (or a task, from `table`) builds into a fresh directory, and record its ref and
        commit."""
        if not project["repo_url"]:
            raise RunError("Set the project's repository in Settings → Projects first.")
        repo_token = self._repo_token(conn, project["repo_url"], log_writer)
        if repo_token:
            log_writer.secrets.append(repo_token)
        log_writer.write(f"Fetching {project['repo_url']}")
        mirror = git.update_mirror(self.settings.work_dir, project["repo_url"], repo_token)
        if run.get("pr_sha"):
            ref, sha = f"pull/{run['pr_number']}", git.verify_commit(mirror, run["pr_sha"])
        else:
            ref, sha = git.resolve(
                mirror,
                project["repo_url"],
                env["ref_kind"],
                env["ref_name"],
                self.release_lookup,
                repo_token,
            )
        conn.execute(
            "update tasks set git_ref = %s, git_sha = %s where id = %s"
            if table == "tasks"
            else "update runs set git_ref = %s, git_sha = %s, checked_out_at = now() where id = %s",
            (ref, sha, run["id"]),
        )
        log_writer.write(f"Checking out {ref} at {sha[:12]}")
        shutil.rmtree(run_dir, ignore_errors=True)
        checkout = run_dir / "repo"
        git.export(mirror, sha, checkout)
        return ref, sha, checkout

    def _newer_commit(self, conn: Conn, run: dict[str, Any], source: Checkout) -> dict[str, Any] | None:
        """The commit another run has since shipped or built from in this run's environment, when it read what the
        environment follows after this one did: {run_id, number, git_ref, git_sha}."""
        if run["pr_number"] is not None:
            return None
        newer = conn.execute(
            "select x.id as run_id, x.number, x.git_ref, x.git_sha from runs x join runs r on r.id = %s"
            " where x.environment_id = r.environment_id and x.id <> r.id and x.kind = 'job' and x.pr_number is null"
            " and x.checked_out_at > r.checked_out_at"
            " and exists (select 1 from run_steps s where s.run_id = x.id and s.kind <> 'run_flights'"
            "   and s.from_run_id is null and s.status not in ('pending', 'skipped', 'cancelled'))"
            " order by x.checked_out_at desc limit 1",
            (run["id"],),
        ).fetchone()
        return newer if newer and newer["git_sha"] != source.sha else None

    def _move_on(
        self,
        conn: Conn,
        run: dict[str, Any],
        project: dict[str, Any],
        source: Checkout,
        newer: dict[str, Any],
        run_dir: Path,
        log_writer: process.RunLog,
    ) -> Checkout:
        """Check out a newer commit for the rest of a run, so a run that waited never puts older code back."""
        log_writer.write(
            f"Run #{newer['number']} has since used {newer['git_ref']} at {newer['git_sha'][:12]},"
            " so the rest of this run does too."
        )
        path = run_dir / f"repo-{newer['git_sha'][:12]}"
        git.export(git.mirror_path(self.settings.work_dir, project["repo_url"]), newer["git_sha"], path)
        conn.execute(
            "update runs set git_ref = %s, git_sha = %s where id = %s",
            (newer["git_ref"], newer["git_sha"], run["id"]),
        )
        return Checkout(newer["git_ref"], newer["git_sha"], path)

    # Maintenance tasks

    def execute_task(self, conn: Conn, task: dict[str, Any]) -> None:
        if task["kind"] == "removal":
            self.execute_removal(conn, task)
        elif task["kind"] == "cleanup":
            self.execute_cleanup(conn, task)
        else:
            self.execute_docs(conn, task)

    def execute_docs(self, conn: Conn, task: dict[str, Any]) -> None:
        """Render an environment's docs from the commit it follows: install its packages, parse it, and build the
        site from the manifest. Parsing connects to nothing, so it needs no token."""
        run_dir = self.settings.work_dir / "tasks" / str(task["id"])
        log_writer = process.RunLog(conn, task["id"], table="tasks")
        heartbeat = process.Heartbeat(self.connect, task["id"], self.heartbeat_seconds, table="tasks")
        heartbeat.start()
        try:
            env = conn.execute(ENVIRONMENT_FOR_RUN, (task["environment_id"],)).fetchone()
            assert env is not None
            project = conn.execute(
                "select name, repo_url, dbt_project_dir, pages_dir from projects where id = %s",
                (env["project_id"],),
            ).fetchone()
            assert project is not None
            try:
                supported = versions.supported_duckdb_version(self.settings.duckdb_version_url)
            except RunError:
                supported = None  # Parsing doesn't connect, so it can go ahead without knowing.
            choice = self.choose_dbt(conn, env, supported, log_writer)
            log_writer.write(f"Using dbt {choice.dbt_version} ({'pinned' if choice.pinned else 'default'})")
            conn.execute(
                "update tasks set dbt_version = %s, duckdb_version = %s where id = %s",
                (choice.dbt_version, choice.duckdb_version, task["id"]),
            )
            ref, sha, checkout = self._checkout(conn, task, env, project, log_writer, run_dir, table="tasks")
            project_dir = (checkout / project["dbt_project_dir"]).resolve()
            if not project_dir.is_relative_to(checkout.resolve()):
                raise RunError("The dbt project directory must be inside the repository.")
            profiles_dir = run_dir / "profiles"
            profiles_dir.mkdir(parents=True)
            (profiles_dir / "profiles.yml").write_text(
                profiles.render(profiles.profile_name(project_dir), env, ingest.run_attachments(conn, env))
            )
            base = [
                "--project-dir",
                str(project_dir),
                "--profiles-dir",
                str(profiles_dir),
                "--target",
                env["dbt_target"],
            ]
            commands = [["parse"]]
            if any((project_dir / name).is_file() for name in steps.PACKAGE_FILES):
                commands.insert(0, ["deps"])
            child_env = self._child_env(run_dir, None)
            for args in commands:
                log_writer.write("$ " + shown_command(args, env["dbt_target"], []))
                exit_code, cancelled = process.run(
                    [str(choice.binary), *args, *base],
                    cwd=project_dir,
                    env=child_env,
                    log=log_writer,
                    should_cancel=heartbeat.cancel_requested.is_set,
                )
                if cancelled:
                    self._finish(conn, task["id"], "cancelled", exit_code=exit_code, table="tasks")
                    return
                if exit_code != 0:
                    error = process.killed_message(exit_code) or f"dbt {args[0]} failed."
                    log_writer.write(error)
                    self._finish(conn, task["id"], "failed", exit_code=exit_code, error=error, table="tasks")
                    return
            docs_site.publish(
                conn,
                self.settings.artifacts_dir,
                task_id=task["id"],
                env=env,
                project=project,
                checkout=checkout,
                manifest_path=project_dir / "target" / "manifest.json",
                git_sha=sha,
                git_ref=ref,
                write_log=log_writer.write,
            )
            self._finish(conn, task["id"], "success", exit_code=0, table="tasks")
        except KeyboardInterrupt:
            log_writer.write("Stopped: the worker was shut down.")
            self._finish(
                conn, task["id"], "error", error="The worker was shut down during this task.", table="tasks"
            )
            raise
        except RunError as e:
            log_writer.write(f"Stopped: {e}")
            self._finish(conn, task["id"], "error", error=str(e), table="tasks")
        except Exception as e:
            log.exception("Task %s failed unexpectedly", task["id"])
            log_writer.write("Stopped by an internal error; see the worker log.")
            self._finish(
                conn, task["id"], "error", error=f"Internal error: {type(e).__name__}", table="tasks"
            )
        finally:
            heartbeat.stop()
            log_writer.flush()
            shutil.rmtree(run_dir, ignore_errors=True)

    def execute_cleanup(self, conn: Conn, run: dict[str, Any]) -> None:
        """Drop what a closed pull request's runs made: its database, or its schemas in the environment's."""
        log_writer = process.RunLog(conn, run["id"], table="tasks")
        heartbeat = process.Heartbeat(self.connect, run["id"], self.heartbeat_seconds, table="tasks")
        heartbeat.start()
        try:
            env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
            assert env is not None
            number = run["pr_number"]
            log_writer.write(f"Cleaning up pull request #{number} in {env['name']}")
            # First, since it needs no token.
            if docs_site.remove_preview(conn, self.settings.artifacts_dir, env["id"], number):
                log_writer.write("Removed the docs preview")
            token = self._open_token(env)
            log_writer.secrets.append(token)
            self._delete_pr_flights(conn, env, token, number, log_writer)
            self._delete_previews(conn, env, token, number, log_writer)
            # What its builds went into and what its flights loaded, as recorded when Duckbuild made them.
            made = [
                r["name"]
                for r in conn.execute(
                    "select name from pull_request_databases"
                    " where project_id = %s and pr_number = %s and environment_id = %s order by name",
                    (env["project_id"], number, env["id"]),
                ).fetchall()
            ]
            if run["database_override"] and run["database_override"] not in made:
                # Never drop a database Duckbuild didn't make, whatever its name.
                log_writer.write(f"Left {run['database_override']} alone: Duckbuild didn't make it.")
            for name in made:
                if self.drop_pr_database(token, name, self.settings.work_dir):
                    log_writer.write(f"Dropped database {name}")
                else:
                    log_writer.write(f"The database {name} was already gone.")
                conn.execute(
                    "delete from pull_request_databases"
                    " where project_id = %s and pr_number = %s and environment_id = %s and name = %s",
                    (env["project_id"], number, env["id"], name),
                )
            if run["schema_override"]:
                dropped = self.drop_pr_schemas(token, env["target_database"], number, self.settings.work_dir)
                for schema in dropped:
                    log_writer.write(f"Dropped schema {schema}")
                if not dropped:
                    log_writer.write(f"There were no schemas starting with {run['schema_override']}.")
            self._finish(conn, run["id"], "success", table="tasks")
        except RunError as e:
            log_writer.write(f"Stopped: {e}")
            self._finish(conn, run["id"], "error", error=str(e), table="tasks")
        except Exception as e:
            log.exception("Cleanup task %s failed unexpectedly", run["id"])
            log_writer.write("Stopped by an internal error; see the worker log.")
            self._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}", table="tasks")
        finally:
            heartbeat.stop()
            log_writer.flush()

    def _delete_previews(
        self, conn: Conn, env: dict[str, Any], token: str, number: int, log_writer: process.RunLog
    ) -> None:
        """Delete the guides and dives the pull request's CI runs published as previews."""
        for kind, open_api in (("guide", self.guide_api), ("dive", self.dive_api)):
            rows = conn.execute(
                "select * from pull_request_previews where environment_id = %s and pr_number = %s and kind = %s"
                " order by path",
                (env["id"], number, kind),
            ).fetchall()
            if not rows:
                continue
            with open_api(token, self.settings.work_dir) as api:
                for row in rows:
                    if previews.delete(conn, api, row, log_writer):
                        log_writer.write(f"Deleted the {kind} preview of {row['path']}")

    def execute_removal(self, conn: Conn, task: dict[str, Any]) -> None:
        """Delete from MotherDuck the guides and dives people asked to, which have left the repository."""
        log_writer = process.RunLog(conn, task["id"], table="tasks")
        heartbeat = process.Heartbeat(self.connect, task["id"], self.heartbeat_seconds, table="tasks")
        heartbeat.start()
        try:
            env = conn.execute(ENVIRONMENT_FOR_RUN, (task["environment_id"],)).fetchone()
            assert env is not None
            token = self._open_token(env)
            log_writer.secrets.append(token)
            ok = True
            for what, open_api, work in (
                ("guides", self.guide_api, guide_work),
                ("dives", self.dive_api, dive_work),
            ):
                asked = sql.SQL(
                    "select 1 from {} where environment_id = %s and delete_requested_by is not null"
                )
                if conn.execute(asked.format(sql.Identifier(what)), (env["id"],)).fetchone():
                    with open_api(token, self.settings.work_dir) as api:
                        ok = work.delete(conn, api, env, log_writer) and ok
            self._finish(conn, task["id"], "success" if ok else "failed", table="tasks")
        except RunError as e:
            log_writer.write(f"Stopped: {e}")
            self._finish(conn, task["id"], "error", error=str(e), table="tasks")
        except Exception as e:
            log.exception("Removal task %s failed unexpectedly", task["id"])
            log_writer.write("Stopped by an internal error; see the worker log.")
            self._finish(
                conn, task["id"], "error", error=f"Internal error: {type(e).__name__}", table="tasks"
            )
        finally:
            heartbeat.stop()
            log_writer.flush()
            # What's still here can be asked for again, unless a later task is about to see to it.
            for what in ("guides", "dives"):
                conn.execute(
                    sql.SQL(
                        "update {} set delete_requested_by = null where environment_id = %(env)s and not exists"
                        " (select 1 from tasks where environment_id = %(env)s and kind = 'removal'"
                        "   and status = 'queued')"
                    ).format(sql.Identifier(what)),
                    {"env": task["environment_id"]},
                )

    def _delete_pr_flights(
        self, conn: Conn, env: dict[str, Any], token: str, number: int, log_writer: process.RunLog
    ) -> None:
        """Delete the flights a pull request's runs made. They're Duckbuild's own, named after the pull request."""
        made = conn.execute(
            "select name, flight_id from pull_request_flights where environment_id = %s and pr_number = %s"
            " order by name",
            (env["id"], number),
        ).fetchall()
        if not made:
            return
        with self.flight_api(token, self.settings.work_dir) as api:
            for flight in made:
                try:
                    api.delete(flight["flight_id"])
                    log_writer.write(f"Deleted flight {flight['name']}")
                except RunError as e:
                    if "not found" not in str(e).lower() and "could not find" not in str(e).lower():
                        raise
                    log_writer.write(f"The flight {flight['name']} was already gone.")
                conn.execute(
                    "delete from pull_request_flights where environment_id = %s and pr_number = %s and name = %s",
                    (env["id"], number, flight["name"]),
                )

    def execute_diff_save(self, conn: Conn, run: dict[str, Any]) -> None:
        """Write a pull request run's data diff to MotherDuck: every differing row, beside the pull request's build.

        It goes through the environment's queue, so it never reads a build halfway through, and it writes where the
        pull request's cleanup drops it.
        """
        log_writer = process.RunLog(conn, run["id"])
        heartbeat = process.Heartbeat(self.connect, run["id"], self.heartbeat_seconds)
        heartbeat.start()
        try:
            env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
            assert env is not None
            diff = conn.execute(
                "select d.run_id, r.job_id from data_diffs d join runs r on r.id = d.run_id where d.save_run_id = %s",
                (run["id"],),
            ).fetchone()
            if diff is None:
                raise RunError("The data diff to save is gone.")
            stored = diffs.load(conn, diff["run_id"])
            assert stored is not None
            models = [m for m in stored["models"] if m["change"] == "compared" and m["differs"]]
            location = data_diff.save_location(
                run["database_override"], run["schema_override"], env["target_database"]
            )
            token = self._open_token(env)
            log_writer.secrets.append(token)
            log_writer.write(
                f"Saving the data diff of run {diff['run_id']} to {'.'.join(location)}: "
                f"{len(models)} model{'s' if len(models) != 1 else ''} that changed. It compares the tables as"
                " they are now."
            )
            made = self.run_save(
                token,
                models,
                location,
                self.settings.work_dir,
                log_writer.write,
                self._diff_reads(conn, {**run, "raw_clone": None, "job_id": diff["job_id"]}, env),
            )
            conn.execute(
                "update data_diffs set saved_to = %s, saved_tables = %s where run_id = %s",
                (".".join(location), made, diff["run_id"]),
            )
            self._finish(conn, run["id"], "success")
        except RunError as e:
            log_writer.write(f"Run stopped: {e}")
            self._finish(conn, run["id"], "error", error=str(e))
        except Exception as e:
            log.exception("Saving the diff in run %s failed unexpectedly", run["id"])
            log_writer.write("Run stopped by an internal error; see the worker log.")
            self._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
        finally:
            heartbeat.stop()
            log_writer.flush()

    # Reconcile

    def process_reconcile(self) -> int:
        """Read the accounts for requested plans, and apply the plans a person confirmed. Returns how many."""
        handled = 0
        with self.connect() as conn:
            conn.execute(
                "update reconcile_plans set status = 'failed', finished_at = now(),"
                " error = 'The worker handling this stopped responding.'"
                " where status in ('reading', 'applying')"
                f" and started_at < now() - interval '{RECONCILE_STALE_AFTER}'"
            )
            while plan := conn.execute(
                "update reconcile_plans set status = case status when 'requested' then 'reading' else 'applying' end,"
                " started_at = now(), worker = %s"
                " where id = (select id from reconcile_plans where status in ('requested', 'apply_requested')"
                "             order by id limit 1 for update skip locked)"
                " returning *",
                (self.name,),
            ).fetchone():
                handled += 1
                try:
                    if plan["status"] == "reading":
                        self.read_plan(conn, plan)
                    else:
                        self.apply_plan(conn, plan)
                except Exception as e:
                    log.exception("Reconcile plan %s failed unexpectedly", plan["id"])
                    conn.execute(
                        "update reconcile_plans set status = 'failed', finished_at = now(), error = %s"
                        " where id = %s",
                        (f"Internal error: {type(e).__name__}", plan["id"]),
                    )
        return handled

    def _plan_fix(self, conn: Conn, run: dict[str, Any]) -> str:
        """Read the project's reconcile plan for a blocked run, so its page can offer what fixes it. Returns a line
        for the log. Never raises: the run is already over, and its page can ask for the plan again."""
        row = conn.execute(
            "insert into reconcile_plans (project_id, kind, status, run_id, worker, started_at)"
            " select project_id, 'check', 'reading', id, %s, now() from runs where id = %s"
            " on conflict (project_id) where status in ('requested', 'reading', 'apply_requested', 'applying')"
            " do nothing returning *",
            (self.name, run["id"]),
        ).fetchone()
        if row is None:
            return "A reconcile of this project is under way, so the plan that fixes this run wasn't read."
        try:
            self.read_plan(conn, row)
        except Exception as e:
            log.exception("Reading the fix for run %s failed", run["id"])
            conn.execute(
                "update reconcile_plans set status = 'failed', finished_at = now(), error = %s where id = %s",
                (f"Internal error: {type(e).__name__}", row["id"]),
            )
            return "The plan that fixes this run couldn't be read."
        return "Read the reconcile plan: this run's page shows what fixes it."

    def _rerun_after_fix(self, conn: Conn, plan: dict[str, Any]) -> None:
        """Once a blocked run's fix is applied, run it again, started by whoever applied it."""
        if not plan.get("run_id") or not plan.get("rerun_by"):
            return
        try:
            new_id = reruns.start(conn, plan["run_id"], plan["rerun_by"])
        except runs.InactiveEnvironment:
            return  # Switched off since; whoever turns it back on can run it again.
        conn.execute("update reconcile_plans set rerun_id = %s where id = %s", (new_id, plan["id"]))

    def _connection_token(self, conn: Conn, connection_id: int) -> str:
        row = conn.execute(
            "select s.sealed from connections c left join secrets s on s.id = c.token_secret_id where c.id = %s",
            (connection_id,),
        ).fetchone()
        if row is None or row["sealed"] is None:
            raise RunError("The connection has no token.")
        return self._open_token(row)

    def read_plan(self, conn: Conn, plan: dict[str, Any]) -> None:
        """Read every connection the project's environments use, once each, and store the plan."""
        envs = reconcile.load_environments(conn, plan["project_id"])
        connection_ids = sorted({e["connection_id"] for e in envs})
        # The accounts of readers in other projects are read too, for the roles they're in.
        readers = {
            c for e in envs for s in e["shares"] for d in s.get("derived", []) for c in d["connection_ids"]
        }
        observed: dict[str, Any] = {}
        for connection_id in sorted(set(connection_ids) | readers):
            try:
                token = self._connection_token(conn, connection_id)
                account = conn.execute(
                    "select username from connections where id = %s", (connection_id,)
                ).fetchone()
                observed[str(connection_id)] = self.read_account(
                    token, self.settings.work_dir, username=account["username"] if account else None
                )
            except RunError as e:
                observed[str(connection_id)] = {"error": str(e)}
        observed["relations"] = self._read_leftovers(conn, envs, observed)
        with conn.transaction():
            # Environments read for the first time adopt what they already have, rather than recreate it.
            adopted = reconcile.imports(envs, observed, reconcile.claims(conn, connection_ids))
            reconcile.record_imports(conn, adopted, plan["requested_by"])
            first = [
                e["id"]
                for e in envs
                if e["imported_at"] is None and "error" not in observed.get(str(e["connection_id"]), {})
            ]
            if first:
                conn.execute("update environments set imported_at = now() where id = any(%s)", (first,))
                envs = reconcile.load_environments(conn, plan["project_id"])
            reconcile.record_share_urls(conn, observed)
            ops, findings, forget = reconcile.plan(envs, observed, reconcile.claims(conn, connection_ids))
            reconcile.forget_removed(conn, forget)
            reconcile.store_plan(conn, plan["id"], observed, adopted, ops, findings)
            if plan["kind"] == "share":
                self._share_now(conn, plan, ops)

    def _share_now(self, conn: Conn, plan: dict[str, Any], ops: list[dict[str, Any]]) -> None:
        """For a plan asked for to share one database, apply that share's create and grants straight away, and
        nothing else: they only add. The rest waits for a person, as in any plan."""
        share = conn.execute(
            "select environment_id, name from environment_shares where id = %s", (plan["share_id"],)
        ).fetchone()
        for o in ops:
            o["selected"] = (
                share is not None
                and o["action"] in ("create_share", "grant")
                and o["environment_id"] == share["environment_id"]
                and o.get("share") == share["name"]
            )
        conn.execute(
            "update reconcile_plans set status = 'apply_requested', applied_by = requested_by, applied_at = now(),"
            " operations = %s where id = %s",
            (Jsonb(ops), plan["id"]),
        )

    def _read_leftovers(
        self, conn: Conn, envs: list[dict[str, Any]], observed: dict[str, Any]
    ) -> dict[str, Any]:
        """For each environment that builds with dbt, the tables and views in its databases that its latest manifest
        doesn't build. Flights write to its raw database, so that isn't looked in.

        A database another environment on the same account also owns or builds into isn't looked in, since this
        environment's manifest can't say what the other one makes there.
        """
        out: dict[str, Any] = {}
        for env in envs:
            if not env["target_database"] or "error" in observed.get(
                str(env["connection_id"]), {"error": ""}
            ):
                continue
            state = conn.execute(
                "select run_id from environment_state where environment_id = %s", (env["id"],)
            ).fetchone()
            manifest_path = (
                artifacts.run_artifacts_dir(self.settings.artifacts_dir, state["run_id"]) / "manifest.json"
                if state
                else None
            )
            if state is None or manifest_path is None or not manifest_path.is_file():
                out[str(env["id"])] = {"unchecked": "It has no successful run to compare with yet."}
                continue
            try:
                manifest = json.loads(manifest_path.read_text())
            except ValueError:
                out[str(env["id"])] = {
                    "unchecked": f"The manifest of run {state['run_id']} couldn't be read."
                }
                continue
            databases = reconcile.owned_databases(env) - {env["raw_database"]}
            shared = {
                r["name"]: r["environment"]
                for r in conn.execute(
                    "select lower(d.name) as name, e.name as environment from environments e"
                    " cross join lateral (select e.target_database as name union select e.raw_database union"
                    " select name from environment_databases where environment_id = e.id) d"
                    " where e.connection_id = %s and e.id <> %s and d.name is not null",
                    (env["connection_id"], env["id"]),
                ).fetchall()
            }
            scope = reconcile.manifest_scope(manifest, {d for d in databases if d.lower() not in shared})
            skipped = sorted([d, shared[d.lower()]] for d in databases if d.lower() in shared)
            try:
                token = self._connection_token(conn, env["connection_id"])
                present = self.read_relations(token, scope["schemas"], self.settings.work_dir)
            except RunError as e:
                out[str(env["id"])] = {"unchecked": str(e)}
                continue
            out[str(env["id"])] = {
                "run_id": state["run_id"],
                "leftover": reconcile.leftovers(scope, present),
                "skipped": skipped,
            }
        return out

    def apply_plan(self, conn: Conn, plan: dict[str, Any]) -> None:
        """Run each operation a person confirmed, as the connection that owns what it changes.

        Every operation is recorded in the audit log under the person who applied the plan, with its outcome.
        A failed operation doesn't stop the rest; the plan shows which failed and why.
        """
        ops = plan["operations"]
        tokens: dict[int, str] = {}
        failed = False
        # Shares this apply replaced, by account: replacing drops every grant, so a revoke on one has nothing left
        # to revoke, and its re-grants are the ones it keeps.
        replaced: set[tuple[int, str]] = set()
        for o in ops:
            if not o.get("selected") or o.get("kept"):
                o["outcome"] = "skipped"
                continue
            if o["action"] == "revoke" and (o["connection_id"], o.get("share")) in replaced:
                o["outcome"], o["note"] = "done", "Replacing the share removed it."
                continue
            try:
                if o["connection_id"] not in tokens:
                    tokens[o["connection_id"]] = self._connection_token(conn, o["connection_id"])
                if o.get("url_from"):
                    o["statements"] = [self._planned_attach(conn, tokens, o)]
                self.run_statements(tokens[o["connection_id"]], o["statements"], self.settings.work_dir)
                o["outcome"] = "done"
                if o["action"] == "replace_share":
                    replaced.add((o["connection_id"], o["share"]))
                    # A replaced share has a new URL, which developers' profiles attach it by.
                    if error := self._record_share_url(conn, tokens, o["share_id"]):
                        o["note"] = error
                if o.get("record_table"):
                    reconcile.forget_removed(conn, [{"table": o["record_table"], "id": o["record_id"]}])
            except RunError as e:
                o["outcome"], o["error"], failed = "failed", str(e), True
            audit.record(
                conn,
                plan["applied_by"],
                f"reconcile.{o['action']}",
                "environment",
                o["environment_id"],
                {
                    "summary": o["summary"],
                    "sql": o["statements"],
                    "outcome": o["outcome"],
                    "error": o.get("error"),
                },
            )
            # Progress as it goes, so the page shows each operation finish.
            conn.execute("update reconcile_plans set operations = %s where id = %s", (Jsonb(ops), plan["id"]))
        error = None
        if plan.get("share_id") and not failed:
            error = self._record_share_url(conn, tokens, plan["share_id"])
            failed = error is not None
        conn.execute(
            "update reconcile_plans set status = %s, operations = %s, error = coalesce(%s, error),"
            " finished_at = now() where id = %s",
            ("failed" if failed else "applied", Jsonb(ops), error, plan["id"]),
        )
        if not failed:
            self._rerun_after_fix(conn, plan)

    def _record_share_url(self, conn: Conn, tokens: dict[int, str], share_id: int) -> str | None:
        """Read a share's URL from its owner once it exists, for the page that asked for it. Returns why it
        couldn't, if it couldn't."""
        row = conn.execute(
            "select s.name, e.connection_id from environment_shares s join environments e on e.id = s.environment_id"
            " where s.id = %s",
            (share_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            if row["connection_id"] not in tokens:
                tokens[row["connection_id"]] = self._connection_token(conn, row["connection_id"])
            url = self.share_url(tokens[row["connection_id"]], row["name"], self.settings.work_dir)
        except RunError as e:
            return str(e)
        if url is None:
            return f"Share {row['name']} doesn't exist in MotherDuck."
        conn.execute("update environment_shares set url = %s where id = %s", (url, share_id))
        return None

    def _planned_attach(self, conn: Conn, tokens: dict[int, str], o: dict[str, Any]) -> str:
        """The attach for a share the same plan created: its URL is read from its owner now that it exists."""
        owner, name = o["url_from"]["connection_id"], o["url_from"]["share"]
        if owner not in tokens:
            tokens[owner] = self._connection_token(conn, owner)
        url = self.share_url(tokens[owner], name, self.settings.work_dir)
        if url is None:
            raise RunError(f"Share {name} doesn't exist, so there's nothing to attach. Did creating it fail?")
        return reconcile.attach_sql(url, name)

    def _deployment_started(self, conn: Conn, run_id: int, log_writer: process.RunLog) -> None:
        """Report a run that ships code to GitHub as a deployment. Never allowed to fail the run."""
        try:
            app = self.github_config(conn).app
            if app is not None:
                line = deployments.started(conn, app, run_id, self.settings.base_url)
                if line:
                    log_writer.write(line)
        except Exception:
            log.exception("Couldn't report run %s to GitHub as a deployment", run_id)

    def _deployment_finished(self, conn: Conn, run_id: int) -> None:
        try:
            row = conn.execute("select github_deployment_id from runs where id = %s", (run_id,)).fetchone()
            app = self.github_config(conn).app if row and row["github_deployment_id"] else None
            if app is not None:
                deployments.finished(conn, app, run_id, self.settings.base_url)
        except Exception:
            log.exception("Couldn't update run %s's GitHub deployment", run_id)

    def _alert(self, conn: Conn, run_id: int) -> None:
        self._deployment_finished(conn, run_id)
        pr = conn.execute("select pr_number from runs where id = %s", (run_id,)).fetchone()
        if pr and pr["pr_number"] is not None:
            # A pull request run answers on the pull request. Job alerts follow the job's own history,
            # which a branch that's still being worked on would flip back and forth, and its webhooks
            # (a deploy hook, say) are for what the environment builds, not a branch.
            self._report_ci(conn, run_id, "finished")
            return
        try:
            with conn.transaction():
                alerts.on_run_finished(conn, run_id, self.settings.base_url)
        except Exception:
            log.exception("Couldn't evaluate alerts for run %s", run_id)
        try:
            with conn.transaction():
                job_webhooks.on_run_finished(conn, run_id, self.settings.base_url)
        except Exception:
            log.exception("Couldn't queue webhooks for run %s", run_id)

    def deliver_alerts(self) -> int:
        with self.connect() as conn:
            return alerts.deliver_pending(conn, self.settings)

    def deliver_invites(self) -> int:
        with self.connect() as conn:
            return invites.deliver_pending(conn, self.settings)

    def follow_host_change(self) -> None:
        """After the instance moves to a new host name: email people their links to add a passkey for it, and point
        the GitHub App's webhook at it."""
        with self.connect() as conn:
            hosts.deliver_pending(conn, self.settings)
            if conn.execute("select 1 from host_changes where github_status = 'pending'").fetchone():
                hosts.point_github_hook(conn, self.settings, self.github_config(conn).app)

    def deliver_pushes(self) -> int:
        with self.connect() as conn:
            return push.deliver_pending(conn, self.settings, self.send_push)

    def deliver_webhooks(self) -> int:
        with self.connect() as conn:
            return job_webhooks.deliver_pending(conn, self.settings)

    def choose_dbt(
        self, conn: Conn, env: dict[str, Any], supported: str | None, log_writer: process.RunLog
    ) -> versions.Choice:
        """The environment's pinned dbt, or the instance's, installed first if it isn't yet."""
        pinned = env["dbt_version"]
        version, first = (
            (pinned, False) if pinned else dbt_install.default_version(conn, self.settings.dbt_cdn_url)
        )
        if not (self.settings.dbt_dir / version / "dbt").is_file():
            log_writer.write(f"Installing dbt {version}")
        binary, duckdb = dbt_install.ensure(conn, self.settings.dbt_dir, self.settings.dbt_cdn_url, version)
        if first:
            # The instance had no dbt yet: this one is it, as the worker's own check would have made it.
            conn.execute("update instance set dbt_version = coalesce(dbt_version, %s)", (version,))
        versions.check_supported(version, duckdb, supported, pinned=bool(pinned))
        return versions.Choice(version, binary, duckdb, pinned=bool(pinned))

    def _open_token(self, env: dict[str, Any]) -> str:
        if env["sealed"] is None:
            raise Blocked("The environment's connection has no token.")
        if not self.settings.secrets_private_key:
            raise RunError("The worker has no DUCKBUILD_SECRETS_PRIVATE_KEY, so it can't open tokens.")
        try:
            return sealing.open_sealed(self.settings.secrets_private_key, bytes(env["sealed"]))
        except Exception:
            raise RunError(
                "The token couldn't be opened. Was the key pair changed? Set the token again."
            ) from None

    def _run_attachments(self, conn: Conn, run: dict[str, Any], env: dict[str, Any]) -> list[dict[str, Any]]:
        """What the run's profile attaches: the environment's attachments, and the database it defers to.

        With --defer, every model the run doesn't build resolves to the deferred-to environment's relations, by
        their full name. A pull request builds into a database of its own, and a custom run can defer to another
        environment, so that database has to be attached too, under its own name (MotherDuck doesn't alias an
        owned database). Only once there's state to defer to, so a database not built yet isn't asked for.
        """
        attachments = ingest.run_attachments(conn, env)
        if run.get("raw_clone"):
            # What the pull request's flights loaded, under the name its sources use.
            own = {"alias": env["source_name"], "source": f"md:{env['raw_database']}"}
            attachments = [
                {**a, "source": f"md:{run['raw_clone']}"} if own.items() <= a.items() else a
                for a in attachments
            ]
        defer_to = self._defer_environment(conn, run)
        if defer_to is None:
            return attachments
        row = conn.execute(
            "select e.target_database from environments e"
            " join environment_state s on s.environment_id = e.id where e.id = %s",
            (defer_to,),
        ).fetchone()
        database = row["target_database"] if row else None
        if not database or database == env["target_database"]:
            return attachments
        if any(a["alias"] == database for a in attachments):
            return attachments
        return sorted(
            [*attachments, {"alias": database, "source": f"md:{database}"}], key=lambda a: a["alias"]
        )

    def _defer_environment(self, conn: Conn, run: dict[str, Any]) -> int | None:
        """The environment a run defers to: its own, or none.

        It needs to only when it's a pull request's, which builds apart from the environment, or when a command picks
        what to build by comparing with the environment's last build. Any other builds where everything it doesn't
        build already is.
        """
        if run["pr_number"] is not None:
            return run["environment_id"]
        commands = conn.execute(
            "select args from run_steps where run_id = %s and kind = 'dbt' and from_run_id is null",
            (run["id"],),
        ).fetchall()
        return run["environment_id"] if any(steps.compares(c["args"]) for c in commands) else None

    def _state_args(self, conn: Conn, run: dict[str, Any], log_writer: process.RunLog) -> list[str]:
        defer_to = self._defer_environment(conn, run)
        if defer_to is None:
            return []
        row = conn.execute(
            "select s.run_id, e.name from environments e"
            " left join environment_state s on s.environment_id = e.id where e.id = %s",
            (defer_to,),
        ).fetchone()
        if row is None:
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
            # dbt v2 validates the semantic manifest only against the dbt platform (a dbt_cloud.yml), which a run
            # here never has, so without this every command with semantic models ends with the same warning. It
            # hides the message; nothing validates the manifest either way.
            "DBT_ENGINE_NO_WARN_SEMANTIC_MANIFEST_VALIDATION": "true",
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
        """Put `dbt deps` before the first dbt step when the project declares packages, unless a step already runs it.

        Each run starts from a clean checkout, so packages have to be installed every time. The step is
        recorded like any other, so the run page shows its output and timing, and a failure stops the run.
        """
        declares = any((project_dir / name).is_file() for name in steps.PACKAGE_FILES)
        if not declares or any(step["args"][:1] == ["deps"] for step in run_steps):
            return run_steps
        at = next(step["position"] for step in run_steps if step["kind"] == steps.DBT)
        # Make room: negate first so the shift never collides with the primary key.
        conn.execute(
            "update run_steps set position = -position where run_id = %s and position >= %s", (run_id, at)
        )
        conn.execute(
            "update run_steps set position = 1 - position where run_id = %s and position < 0", (run_id,)
        )
        conn.execute(
            "insert into run_steps (run_id, position, args) values (%s, %s, %s)", (run_id, at, ["deps"])
        )
        before = [step for step in run_steps if step["position"] < at]
        after = [{**step, "position": step["position"] + 1} for step in run_steps if step["position"] >= at]
        return [
            *before,
            {"position": at, "kind": steps.DBT, "args": ["deps"], "automatic": True},
            *after,
        ]

    def _ship(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        step: dict[str, Any],
        source: Checkout | None,
        token: str,
        heartbeat: process.Heartbeat,
        log_writer: process.RunLog,
    ) -> tuple[str, str | None]:
        """Run a step that isn't a dbt command. Returns its status, and an error when it couldn't finish: that ends
        the step, not the run's record of what its build did before it."""
        kind = step["kind"]
        try:
            if kind == steps.RUN_FLIGHTS:
                wanted = steps.record(steps.run_line(kind, step["args"]))
                if run["pr_number"] is not None:
                    assert source is not None
                    return flight_work.run_pull_request(
                        self, conn, run, env, wanted, source.path, source.sha, token, heartbeat, log_writer
                    ), None
                return flight_work.run_flights(
                    self, conn, run, env, wanted, token, heartbeat, log_writer
                ), None
            assert source is not None
            if kind == steps.CHECK_FLIGHTS:
                return flight_work.check_step(
                    self, conn, run, env, source.path, source.sha, token, log_writer
                ), None
            if kind == steps.DEPLOY_FLIGHTS:
                return flight_work.deploy(
                    self, conn, run, env, source.path, source.sha, token, log_writer
                ), None
            if run["pr_number"] is not None:
                preview = previews.publish_guides if kind == steps.PUBLISH_GUIDES else previews.publish_dives
                return preview(self, conn, run, env, source.path, source.sha, token, log_writer), None
            work = guide_work if kind == steps.PUBLISH_GUIDES else dive_work
            return work.publish(
                self, conn, run, env, source.path, source.ref, source.sha, token, log_writer
            ), None
        except Cancelled:
            log_writer.write("Cancelled.")
            return "cancelled", None
        except RunError as e:
            log_writer.write(f"{steps.LABELS[kind]} stopped: {e}")
            return "error", str(e)
        except Exception as e:
            log.exception("%s in run %s failed unexpectedly", steps.LABELS[kind], run["id"])
            log_writer.write(f"{steps.LABELS[kind]} stopped by an internal error; see the worker log.")
            return "error", f"Internal error: {type(e).__name__}"

    def _narrow(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        run_steps: list[dict[str, Any]],
        log_writer: process.RunLog,
    ) -> bool:
        """Fit a run's dbt steps, in place, to what flights loaded: a scheduled run builds only what landed when its
        job does, and a step that builds what changed also builds what the run's own flights loaded. Returns whether
        there's anything to build."""
        if run["flight_command"]:
            return self._narrow_to_asked(conn, run, env, run_steps, log_writer)
        if run["job_id"] is None:
            return True
        job = conn.execute(
            "select landed_only, other_sources from jobs where id = %s", (run["job_id"],)
        ).fetchone()
        dbt_steps = [s for s in run_steps if s["kind"] == steps.DBT]
        # Whatever it builds, the next run that builds what landed starts from here, or from when an earlier run did the
        # first of its build.
        conn.execute(
            "update runs set landed_until = coalesce(landed_until, now()) where id = %s", (run["id"],)
        )
        if not job or not job["landed_only"] or run["trigger"] != "schedule":
            self._widen_to_own(conn, run, env, dbt_steps, log_writer)
            return True
        narrowed = self._narrow_to_landings(conn, run, env, job, dbt_steps, log_writer)
        for step, changed in zip(dbt_steps, narrowed or [], strict=False):
            step["args"] = changed["args"]
        return narrowed is not None

    def _narrow_to_asked(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        run_steps: list[dict[str, Any]],
        log_writer: process.RunLog,
    ) -> bool:
        """Narrow a custom run's build, in place, to what's downstream of the flights it was asked to build from.
        Returns whether there's anything to build. When there's no telling what they loaded or what reads it, the run
        stops, since a person who named a flight didn't ask for everything to be built."""
        _, wanted = steps.parse_flight_command(run["flight_command"])
        ran, tables, nothing = landings.own_tables(conn, run["id"], wanted)
        if not ran:
            log_writer.write(
                f"{landings.names(wanted)} loaded nothing, so there's nothing downstream to build."
            )
            return False
        conn.execute(
            "insert into run_landings (run_id, flight_run_id) select w.run_id, w.flight_run_id from run_flight_runs w"
            " join flight_runs x on x.id = w.flight_run_id where w.run_id = %s and x.flight_name = any(%s)"
            " on conflict do nothing",
            (run["id"], ran),
        )
        if tables is None:
            raise RunError(
                f"Couldn't tell which tables {landings.names(ran)} loaded, so nothing was built downstream. Have the"
                " flight name them in its @flight-run lines."
            )
        state = conn.execute(
            "select run_id from environment_state where environment_id = %s", (env["id"],)
        ).fetchone()
        found = (
            landings.selectors(
                artifacts.run_artifacts_dir(self.settings.artifacts_dir, state["run_id"]) / "manifest.json",
                tables,
                [(env["raw_database"], env["source_name"])],
            )
            if state
            else None
        )
        if found is None:
            raise RunError(
                f"{env['name']} has no build to say what's downstream, so nothing was built. Run a full build first."
            )
        select = found[0]
        if nothing:
            log_writer.write(f"Leaving out {', '.join(nothing)}, which got no rows.")
        if select:
            log_writer.write(f"Building what reads {', '.join(tables)}: {' '.join(select)}")
        elif tables:
            log_writer.write(f"No dbt source reads {', '.join(tables)}, so there's nothing to build.")
        self._landed_scope(
            conn,
            run["id"],
            "sources" if select else "no_rows" if not tables and nothing else "no_sources",
            [s.removeprefix("source:").removesuffix("+") for s in select],
            nothing,
        )
        for step in run_steps:
            if select and step["kind"] == steps.DBT and (args := landings.narrow(step["args"], select)):
                conn.execute(
                    "update run_steps set args = %s where run_id = %s and position = %s",
                    (args, run["id"], step["position"]),
                )
                step["args"] = args
        return bool(select)

    def _widen_to_own(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        dbt_steps: list[dict[str, Any]],
        log_writer: process.RunLog,
    ) -> None:
        """Add the sources the run's own flights loaded to each step that selects by state:modified."""
        if not any(landings.widen(s["args"], []) for s in dbt_steps):
            return
        ran, tables, nothing = landings.own_tables(conn, run["id"])
        if not ran:
            return
        state_run = landings.state_run(conn, run["job_id"])
        found = (
            landings.selectors(
                artifacts.run_artifacts_dir(self.settings.artifacts_dir, state_run) / "manifest.json",
                tables,
                [(env["raw_database"], env["source_name"])],
            )
            if state_run is not None
            else None
        )
        if found is None:
            return  # No build yet, so there's no state either and everything is built.
        select = found[0]
        if nothing:
            log_writer.write(f"Leaving out {', '.join(nothing)}, which got no rows.")
        if tables is None:
            log_writer.write(
                f"Couldn't tell which tables {landings.names(ran)} loaded, so building every source in"
                f" {env['raw_database']} too."
            )
        elif select:
            log_writer.write(f"Building what reads {', '.join(tables)} too: {' '.join(select)}")
        elif tables:
            log_writer.write(f"No dbt source reads {', '.join(tables)}.")
        if not select:
            return
        for step in dbt_steps:
            if (args := landings.widen(step["args"], select)) is not None:
                conn.execute(
                    "update run_steps set args = %s where run_id = %s and position = %s",
                    (args, run["id"], step["position"]),
                )
                step["args"] = args

    def _narrow_to_landings(
        self,
        conn: Conn,
        run: dict[str, Any],
        env: dict[str, Any],
        job: dict[str, Any],
        run_steps: list[dict[str, Any]],
        log_writer: process.RunLog,
    ) -> list[dict[str, Any]] | None:
        """Narrow a scheduled run of a job that builds what landed to the sources reading what flights loaded since
        its last successful run, and unless the job says not to, the sources that don't come from flights. None when
        there's nothing to build.

        The sources come from the latest successful build's manifest: this environment's. When the tables or the manifest are unknown, the steps run as the job defines them.
        """
        landed, since = landings.take(conn, run, datetime.now(UTC))
        if since is None:
            log_writer.write(
                "There's no successful run to build since, so building everything the job builds."
            )
            self._landed_scope(conn, run["id"], "no_last_run")
            return run_steps
        log_writer.write(
            f"Landed since {since.astimezone(UTC):%Y-%m-%d %H:%M} UTC: {', '.join(landed) or 'nothing'}"
        )
        tables, nothing = landings.landed_tables(conn, run["id"])
        if tables is None:
            log_writer.write("Couldn't tell which tables landed, so building everything the job builds.")
            self._landed_scope(conn, run["id"], "unknown_tables")
            return run_steps
        if nothing:
            log_writer.write(f"Leaving out {', '.join(nothing)}, which got no rows.")
        if not landed and not job["other_sources"]:
            log_writer.write("Nothing has landed since the last successful run, so there's nothing to build.")
            self._landed_scope(conn, run["id"], "nothing_landed")
            return None
        state_run = landings.state_run(conn, run["job_id"])
        found = (
            landings.selectors(
                artifacts.run_artifacts_dir(self.settings.artifacts_dir, state_run) / "manifest.json",
                tables,
                [(f["raw_database"], f["source_name"]) for f in ingest.all_read(conn, env)],
            )
            if state_run is not None
            else None
        )
        if found is None:
            log_writer.write(
                "There's no successful build to find the sources in yet, so building everything the job builds."
            )
            self._landed_scope(conn, run["id"], "no_build", empty=nothing)
            return run_steps
        select, other = found
        if not job["other_sources"]:
            other = []
        scope = (
            "sources"
            if select
            else "nothing_landed"
            if not landed
            else "no_rows"
            if not tables and nothing
            else "no_sources"
        )
        if tables and not select:
            log_writer.write(f"No dbt source reads {', '.join(tables)}.")
        if select:
            log_writer.write(f"Building what reads {', '.join(tables)}: {' '.join(select)}")
        if other:
            log_writer.write(f"Building the sources that don't come from flights: {' '.join(other)}")
        self._landed_scope(
            conn,
            run["id"],
            scope,
            [s.removeprefix("source:").removesuffix("+") for s in select],
            nothing,
            [s.removeprefix("source:").removesuffix("+") for s in other],
        )
        if not select and not other:
            log_writer.write("There's nothing to build.")
            return None
        narrowed = []
        for step in run_steps:
            args = landings.narrow(step["args"], [*select, *other])
            if args is not None:
                conn.execute(
                    "update run_steps set args = %s where run_id = %s and position = %s",
                    (args, run["id"], step["position"]),
                )
                step = {**step, "args": args}
            narrowed.append(step)
        return narrowed

    def _landed_scope(
        self,
        conn: Conn,
        run_id: int,
        scope: str,
        sources: list[str] | None = None,
        empty: list[str] | None = None,
        other: list[str] | None = None,
    ) -> None:
        """Record how a run that builds what landed chose what to build, and the tables it left out, for its page."""
        conn.execute(
            "update runs set landed_scope = %s, landed_sources = %s, landed_empty = %s, other_sources = %s"
            " where id = %s",
            (scope, sources or None, empty or None, other or None, run_id),
        )

    def _settle_steps(self, conn: Conn, run_id: int, status: str) -> None:
        """Close out steps a run won't finish: the one running takes the run's status, the rest are skipped."""
        conn.execute(
            "update run_steps set status = case when status = 'running' then %s::step_status"
            " when %s = 'cancelled' then 'cancelled' else 'skipped' end,"
            " finished_at = case when status = 'running' then now() else finished_at end"
            " where run_id = %s and status in ('pending', 'running')",
            (status if status not in ("success", "blocked") else "error", status, run_id),
        )

    def _finish(
        self,
        conn: Conn,
        run_id: int,
        status: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
        table: str = "runs",
    ) -> None:
        conn.execute(
            f"update {'tasks' if table == 'tasks' else 'runs'} set status = %s, finished_at = now(), exit_code = %s,"
            " error = %s where id = %s and status = 'running'",
            (status, exit_code, error, run_id),
        )


def main(settings: Settings) -> None:
    worker = Worker(settings)
    with psycopg.connect(settings.database_url):
        pass  # Fail fast if the database can't be reached.
    worker.run_forever()
