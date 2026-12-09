"""Publishing a dives environment's dives to MotherDuck, and checking a pull request's dives."""

import logging
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duckbuild import dives, guides
from duckbuild.db import Conn
from duckbuild.worker import process
from duckbuild.worker.errors import RunError

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

log = logging.getLogger(__name__)


def publish(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Check every dive in the environment's dives directory, then publish each one that differs from MotherDuck,
    and delete the ones a person asked to."""
    from duckbuild.worker.main import ENVIRONMENT_FOR_RUN

    run_dir = worker.settings.work_dir / "runs" / str(run["id"])
    log_writer = process.RunLog(conn, run["id"])
    heartbeat = process.Heartbeat(worker.connect, run["id"], worker.heartbeat_seconds)
    heartbeat.start()
    try:
        env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
        assert env is not None
        project = conn.execute("select repo_url from projects where id = %s", (env["project_id"],)).fetchone()
        assert project is not None
        token = worker._open_token(env)
        log_writer.secrets.append(token)
        ref, sha, checkout = worker._checkout(conn, run, env, project, log_writer, run_dir)
        worker._deployment_started(conn, run["id"], log_writer)
        found, problems = dives.scan(checkout, env["dives_dir"])
        if problems:
            for problem in problems:
                log_writer.write(f"Couldn't read {problem}")
            log_writer.write(
                f"Didn't publish anything: every dive in {env['dives_dir']}/ has to be right before any is."
            )
            worker._finish(conn, run["id"], "failed", exit_code=1)
            return
        if found:
            log_writer.write(
                f"Found {len(found)} dive{'s' if len(found) != 1 else ''} in {env['dives_dir']}/: "
                + ", ".join(d.path for d in found)
            )
        else:
            log_writer.write(f"There are no dives in {env['dives_dir']}/ at {sha[:12]}.")
        # What wants a share, for the run's page, where an admin can share it.
        conn.execute(
            "update runs set dives_report = %s where id = %s",
            (Jsonb({"unshared": _unshared(found)}), run["id"]),
        )
        with worker.dive_api(token, worker.settings.work_dir) as api:
            tag = ref.removeprefix("tags/") if env["ref_kind"] in ("release", "prerelease", "tag") else None
            ok = _push(conn, api, env, run, sha, guides.change_comment(sha, tag), found, log_writer)
            ok = _delete(conn, api, env, found, log_writer) and ok
        _missing(conn, env, found, log_writer)
        worker._finish(conn, run["id"], "success" if ok else "failed", exit_code=0 if ok else 1)
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Dives publish %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def check(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Check a pull request's dives as a publish would, and list what publishing them would change. Reading files
    runs no code, so a pull request from a fork is checked too. For dives the environment has no record of, it asks
    MotherDuck what a publish would do, which only reads."""
    from duckbuild.worker.main import ENVIRONMENT_FOR_RUN

    run_dir = worker.settings.work_dir / "runs" / str(run["id"])
    log_writer = process.RunLog(conn, run["id"])
    heartbeat = process.Heartbeat(worker.connect, run["id"], worker.heartbeat_seconds)
    heartbeat.start()
    worker._report_ci(conn, run["id"], "started")
    try:
        env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
        assert env is not None
        project = conn.execute("select repo_url from projects where id = %s", (env["project_id"],)).fetchone()
        assert project is not None
        _, sha, checkout = worker._checkout(conn, run, env, project, log_writer, run_dir)
        found, problems = dives.scan(checkout, env["dives_dir"])
        published = conn.execute(
            "select path, dive_id, title, stated, missing_since from dives where environment_id = %s",
            (env["id"],),
        ).fetchall()
        looked_up = _look_up(worker, conn, env, found, published, log_writer)
        notes = [f"{d.path}: {note}" for d in found for note in d.notes]
        report: dict[str, Any] = {
            "problems": problems,
            "notes": notes,
            "unshared": _unshared(found),
            **dives.compare(found, published, looked_up),
        }
        conn.execute("update runs set dives_report = %s where id = %s", (Jsonb(report), run["id"]))
        log_writer.write(
            f"Found {len(found)} dive{'s' if len(found) != 1 else ''} in {env['dives_dir']}/ at {sha[:12]}."
        )
        for problem in problems:
            log_writer.write(f"Couldn't read {problem}")
        for note in notes:
            log_writer.write(note)
        if report["changes"]:
            log_writer.write(
                f"Compared with what {env['name']} last published and with MotherDuck, publishing would:"
            )
            for change in report["changes"]:
                log_writer.write(f"  {change['path']}: {guides.change_words(change)}")
        else:
            log_writer.write(f"Publishing would change nothing {env['name']} has published.")
        if problems:
            log_writer.write("Publishing this commit would publish nothing until these are fixed.")
        failed = bool(problems) or any(c["change"] == "error" for c in report["changes"])
        worker._finish(conn, run["id"], "failed" if failed else "success", exit_code=1 if failed else 0)
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Dives check %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def _gone(error: RunError) -> bool:
    message = str(error).lower()
    return "could not find" in message or "not found" in message or "does not exist" in message


@dataclass
class Target:
    """The MotherDuck dive a folder publishes to. how is record (the one this environment published), adopt (the
    one its id names), take_over (one the account already owns under the same title), again (the one it published
    is gone, so it's created again), create, or error (it can't be published, and error says why)."""

    how: str
    dive_id: str | None = None
    current: dict[str, Any] | None = None
    error: str | None = None


def _targets(
    conn: Conn, api: Any, env: dict[str, Any], found: list[dives.Dive], only: set[str] | None = None
) -> dict[str, Target]:
    """Where each dive (or each one in `only`, by path) publishes to, with MotherDuck's current version of it."""
    ours = {
        r["path"]: r
        for r in conn.execute("select * from dives where environment_id = %s", (env["id"],)).fetchall()
    }
    # Dives another environment publishes as the same account are its own, even with the same title.
    theirs = {
        str(r["dive_id"])
        for r in conn.execute(
            "select d.dive_id from dives d join environments e on e.id = d.environment_id"
            " where e.connection_id = %s and e.id <> %s",
            (env["connection_id"], env["id"]),
        ).fetchall()
    }
    # A dive is never taken over by title when it's another environment's, this one's, or a folder's id names it.
    claimed = theirs | {str(r["dive_id"]) for r in ours.values()} | {d.dive_id for d in found if d.dive_id}
    owned: list[dict[str, Any]] | None = None
    out: dict[str, Target] = {}
    for dive in found:
        if only is not None and dive.path not in only:
            continue
        row = ours.get(dive.path)
        try:
            if dive.dive_id:
                if dive.dive_id in theirs:
                    raise RunError(
                        f"Its id is dive {dive.dive_id}, which another environment publishing as"
                        f" {env['username']} already publishes."
                    )
                try:
                    current = api.get(dive.dive_id)
                except RunError as e:
                    if not _gone(e):
                        raise
                    raise RunError(
                        f"MotherDuck has no dive {dive.dive_id} that {env['username']} can see. Take the id out"
                        " to publish it as a new dive."
                    ) from None
                same = row is not None and str(row["dive_id"]).lower() == dive.dive_id
                out[dive.path] = Target("record" if same else "adopt", dive.dive_id, current)
                continue
            if row:
                try:
                    out[dive.path] = Target("record", str(row["dive_id"]), api.get(row["dive_id"]))
                except RunError as e:
                    if not _gone(e):
                        raise
                    out[dive.path] = Target("again")
                continue
            # A dive the account already owns under the same title, for example one pushed by hand before, is
            # taken over rather than duplicated.
            if owned is None:
                me = api.whoami()
                owned = [d for d in api.list_dives() if d.get("owner_name") in (None, me)]
            matches = [d for d in owned if d["title"] == dive.title and str(d["id"]) not in claimed]
            if len(matches) > 1:
                raise RunError(
                    f"{env['username']} has {len(matches)} dives called {dive.title}"
                    f" ({', '.join(str(d['id']) for d in matches)}). Set its id to the one to publish to."
                )
            if matches:
                dive_id = str(matches[0]["id"])
                claimed.add(dive_id)
                out[dive.path] = Target("take_over", dive_id, api.get(dive_id))
            else:
                out[dive.path] = Target("create")
        except RunError as e:
            out[dive.path] = Target("error", error=str(e))
    return out


def _look_up(
    worker: Worker,
    conn: Conn,
    env: dict[str, Any],
    found: list[dives.Dive],
    published: list[dict[str, Any]],
    log_writer: process.RunLog,
) -> dict[str, dict[str, Any] | None] | None:
    """What a publish would do to each dive the environment has no record of, as compare takes it, or None when
    MotherDuck couldn't be asked. Only reads."""
    ask = {d.path for d in dives.unrecorded(found, published)}
    if not ask:
        return {}
    try:
        token = worker._open_token(env)
        log_writer.secrets.append(token)
        with worker.dive_api(token, worker.settings.work_dir) as api:
            targets = _targets(conn, api, env, found, ask)
    except Exception as e:
        log_writer.write(f"Couldn't ask MotherDuck about the dives {env['name']} hasn't published yet: {e}")
        return None
    out: dict[str, dict[str, Any] | None] = {}
    for dive in found:
        target = targets.get(dive.path)
        if target is None:
            continue
        if target.how == "error":
            out[dive.path] = {"change": "error", "error": target.error}
        elif target.current is None:
            out[dive.path] = {"change": "new"}
        else:
            current = target.current
            fields = [k for k in dives.STATED_FIELDS if k in dives.changes(dive, current)]
            if target.how == "record":
                out[dive.path] = {"change": "changed", "fields": fields} if fields else None
            else:
                out[dive.path] = {
                    "change": "adopt",
                    "fields": fields,
                    "adopts": current["title"],
                    "version": current["current_version"],
                }
    return out


def _push(
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    run: dict[str, Any],
    sha: str,
    comment: str,
    found: list[dives.Dive],
    log_writer: process.RunLog,
) -> bool:
    ok = True
    targets = _targets(conn, api, env, found)
    for dive in found:
        for note in dive.notes:
            log_writer.write(f"{dive.path}: {note}")
        target = targets[dive.path]
        try:
            if target.how == "error":
                raise RunError(target.error or "")
            if target.how in ("create", "again"):
                if target.how == "again":
                    log_writer.write(f"{dive.path} is no longer in MotherDuck; publishing it again.")
                made = api.create(dive.title, dive.description or "", dive.content, dive.resources)
                dive_id, version = str(made["id"]), made["current_version"]
                # A new dive's access depends on the organization, so it's set either way.
                access, status = dive.access or dives.DEFAULT_ACCESS, dive.status or dives.NEW_STATUS
                api.set_access(dive_id, access)
                if status != dives.NEW_STATUS:
                    api.set_status(dive_id, status, version)
                log_writer.write(
                    f"Created {dive.path} (version {version}, {status}, shared with {_who(access)})"
                )
                _record(conn, env, run, sha, dive, dive_id, access, status, version, True)
                continue
            current = target.current
            assert current is not None and target.dive_id is not None
            if target.how == "take_over":
                log_writer.write(
                    f"Taking over {dive.path}: {env['username']} already has a dive called {dive.title} in"
                    " MotherDuck."
                )
            elif target.how == "adopt":
                log_writer.write(
                    f"Adopting {dive.path}: its id is {current['title']} in MotherDuck (version"
                    f" {current['current_version']})."
                )
            wanted = dives.changes(dive, current)
            dive_id, version = target.dive_id, current["current_version"]
            access, status = current["access"], current["status"] or dives.NEW_STATUS
            if "content" in wanted or "resources" in wanted:
                version = api.update(dive_id, dive.content, dive.resources, comment)
            meta = {k: wanted[k] for k in ("title", "description") if k in wanted}
            if meta:
                api.update_metadata(dive_id, meta)
            if "access" in wanted:
                api.set_access(dive_id, wanted["access"])
                access = wanted["access"]
            # A status the repository states is pinned to the version it publishes, so a new version carries it.
            # A draft is pinned to nothing.
            appended = "content" in wanted or "resources" in wanted
            if "status" in wanted or (appended and dive.status not in (None, dives.NEW_STATUS)):
                assert dive.status is not None
                api.set_status(dive_id, dive.status, version)
                status = dive.status
                wanted.setdefault("status", status)
            if wanted:
                log_writer.write(f"Updated {dive.path}: {dives.describe(wanted)} (version {version})")
            else:
                log_writer.write(f"{dive.path} is up to date (version {version})")
            _record(conn, env, run, sha, dive, dive_id, access, status, version, bool(wanted))
        except RunError as e:
            log_writer.write(f"Couldn't publish {dive.path}: {e}")
            ok = False
    return ok


def _record(
    conn: Conn,
    env: dict[str, Any],
    run: dict[str, Any],
    sha: str,
    dive: dives.Dive,
    dive_id: Any,
    access: str,
    status: str,
    version: int,
    changed: bool,
) -> None:
    conn.execute(
        "insert into dives (environment_id, path, dive_id, title, access, status, version, stated,"
        " published_sha, published_at, published_run_id, unshared)"
        " values (%(env)s, %(path)s, %(id)s, %(title)s, %(access)s, %(status)s, %(version)s, %(stated)s,"
        " %(sha)s, now(), %(run)s, %(unshared)s)"
        " on conflict (environment_id, path) do update set title = excluded.title, access = excluded.access,"
        " unshared = excluded.unshared,"
        " status = excluded.status, version = excluded.version, stated = excluded.stated, missing_since = null,"
        " delete_requested_by = null, dive_id = excluded.dive_id,"
        " published_sha = case when %(changed)s or dives.dive_id <> excluded.dive_id"
        "   then excluded.published_sha else dives.published_sha end,"
        " published_at = case when %(changed)s or dives.dive_id <> excluded.dive_id"
        "   then excluded.published_at else dives.published_at end,"
        " published_run_id = case when %(changed)s or dives.dive_id <> excluded.dive_id"
        "   then excluded.published_run_id else dives.published_run_id end",
        {
            "env": env["id"],
            "path": dive.path,
            "id": str(dive_id),
            "title": dive.title,
            "access": access,
            "status": status,
            "version": version,
            "stated": Jsonb(dives.stated(dive)),
            "sha": sha,
            "run": run["id"],
            "changed": changed,
            # The access published, which may be MotherDuck's when the repository doesn't say.
            "unshared": Jsonb(dives.unshared(dive) if access != "owner" else []),
        },
    )


def _unshared(found: list[dives.Dive]) -> list[dict[str, str]]:
    return [{"path": d.path, **u} for d in found for u in dives.unshared(d)]


def _who(access: str) -> str:
    return "the organization" if access == "organization" else "its owner only"


def _delete(conn: Conn, api: Any, env: dict[str, Any], found: list[dives.Dive], log_writer) -> bool:
    """Delete the dives a person asked to, which are no longer in the repository."""
    ok = True
    for row in conn.execute(
        "select d.*, u.display_name as requested_by_name from dives d"
        " left join users u on u.id = d.delete_requested_by"
        " where d.environment_id = %s and d.missing_since is not null and d.delete_requested_by is not null"
        " and not (d.path = any(%s)) order by d.path",
        (env["id"], [d.path for d in found]),
    ).fetchall():
        try:
            api.delete(row["dive_id"])
        except RunError as e:
            if not _gone(e):
                log_writer.write(f"Couldn't delete {row['path']} from MotherDuck: {e}")
                ok = False
                continue
        conn.execute("delete from dives where id = %s", (row["id"],))
        log_writer.write(
            f"Deleted {row['path']} ({row['title']}) from MotherDuck, as {row['requested_by_name'] or 'someone'}"
            " asked."
        )
    return ok


def _missing(conn: Conn, env: dict[str, Any], found: list[dives.Dive], log_writer: process.RunLog) -> None:
    """Mark dives that are no longer in the repository. They stay in MotherDuck until a person deletes them."""
    for row in conn.execute(
        "update dives set missing_since = coalesce(missing_since, now())"
        " where environment_id = %s and not (path = any(%s)) and missing_since is null returning path",
        (env["id"], [d.path for d in found]),
    ).fetchall():
        log_writer.write(
            f"{row['path']} is no longer in {env['dives_dir']}/. It stays in MotherDuck until someone deletes"
            " it from this environment's page."
        )
