"""Publishing a guides environment's guides to MotherDuck, and checking a pull request's guides."""

import logging
import shutil
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duck_wrangler import guides
from duck_wrangler.db import Conn
from duck_wrangler.worker import process
from duck_wrangler.worker.errors import RunError

if TYPE_CHECKING:
    from duck_wrangler.worker.main import Worker

log = logging.getLogger(__name__)


def publish(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Check every guide in the environment's guides directory, then publish each one that differs from
    MotherDuck, and delete the ones a person asked to."""
    from duck_wrangler.worker.main import ENVIRONMENT_FOR_RUN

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
        _, sha, checkout = worker._checkout(conn, run, env, project, log_writer, run_dir)
        worker._deployment_started(conn, run["id"], log_writer)
        found, problems = guides.scan(checkout, env["guides_dir"])
        if problems:
            for problem in problems:
                log_writer.write(f"Couldn't read {problem}")
            log_writer.write(
                f"Didn't publish anything: every guide in {env['guides_dir']}/ has to be right before any is."
            )
            worker._finish(conn, run["id"], "failed", exit_code=1)
            return
        if found:
            log_writer.write(
                f"Found {len(found)} guide{'s' if len(found) != 1 else ''} in {env['guides_dir']}/: "
                + ", ".join(g.path for g in found)
            )
        else:
            log_writer.write(f"There are no guides in {env['guides_dir']}/ at {sha[:12]}.")
        with worker.guide_api(token, worker.settings.work_dir) as api:
            ok = _push(conn, api, env, run, sha, found, log_writer)
            ok = _delete(conn, api, env, found, log_writer) and ok
        _missing(conn, env, found, log_writer)
        worker._finish(conn, run["id"], "success" if ok else "failed", exit_code=0 if ok else 1)
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Publish run %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def check(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Check a pull request's guides as a publish would, and list what publishing them would change. It needs no
    token and publishes nothing, so a pull request from a fork is checked too: reading files runs no code."""
    from duck_wrangler.worker.main import ENVIRONMENT_FOR_RUN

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
        found, problems = guides.scan(checkout, env["guides_dir"])
        published = conn.execute(
            "select path, title, stated, missing_since from guides where environment_id = %s", (env["id"],)
        ).fetchall()
        report = {"problems": problems, **guides.compare(found, published)}
        conn.execute("update runs set guides_report = %s where id = %s", (Jsonb(report), run["id"]))
        log_writer.write(
            f"Found {len(found)} guide{'s' if len(found) != 1 else ''} in {env['guides_dir']}/ at {sha[:12]}."
        )
        for problem in problems:
            log_writer.write(f"Couldn't read {problem}")
        for guide in found:
            for note in guide.notes:
                log_writer.write(f"{guide.path}: {note}")
        if report["changes"]:
            log_writer.write(f"Compared with what {env['name']} last published, publishing would:")
            for change in report["changes"]:
                log_writer.write(f"  {change['path']}: {guides.change_words(change)}")
        else:
            log_writer.write(f"Publishing would change nothing {env['name']} has published.")
        if problems:
            log_writer.write("Publishing this commit would publish nothing until these are fixed.")
        worker._finish(conn, run["id"], "failed" if problems else "success", exit_code=1 if problems else 0)
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Guides check %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def _gone(error: RunError) -> bool:
    return "could not find" in str(error).lower()


def _push(
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    run: dict[str, Any],
    sha: str,
    found: list[guides.Guide],
    log_writer: process.RunLog,
) -> bool:
    ok = True
    ours = {
        r["path"]: r
        for r in conn.execute("select * from guides where environment_id = %s", (env["id"],)).fetchall()
    }
    # Guides another environment publishes as the same account are its own, even with the same title.
    theirs = {
        str(r["guide_id"])
        for r in conn.execute(
            "select g.guide_id from guides g join environments e on e.id = g.environment_id"
            " where e.connection_id = %s and e.id <> %s",
            (env["connection_id"], env["id"]),
        ).fetchall()
    }
    mine = {str(r["guide_id"]) for r in ours.values()}
    me: str | None = None
    listed: dict[str | None, list[dict[str, Any]]] = {}
    comment = guides.change_comment(sha)
    for guide in found:
        for note in guide.notes:
            log_writer.write(f"{guide.path}: {note}")
        row = ours.get(guide.path)
        try:
            current = None
            if row:
                try:
                    current = api.get(row["guide_id"])
                except RunError as e:
                    if not _gone(e):
                        raise
                    log_writer.write(f"{guide.path} is no longer in MotherDuck; publishing it again.")
            if current is None and row is None:
                # A guide the account already has under the same topic and title, for example one written by
                # hand before, is taken over rather than duplicated.
                if me is None:
                    me = api.whoami()
                if guide.topic not in listed:
                    listed[guide.topic] = api.list_guides(guide.topic)
                match = next(
                    (
                        g
                        for g in listed[guide.topic]
                        if g["title"] == guide.title
                        and g["owner_name"] == me
                        and str(g["id"]) not in theirs | mine
                    ),
                    None,
                )
                if match:
                    current = api.get(match["id"])
                    log_writer.write(
                        f"Taking over {guide.path}: {env['service_account']} already has a guide called"
                        f" {guide.title} in MotherDuck."
                    )
            if current is None:
                made = api.create(
                    {
                        "title": guide.title,
                        "topic": guide.topic,
                        "description": guide.description,
                        "access": guide.access or guides.DEFAULT_ACCESS,
                        "content": guide.content,
                        "references": guide.references,
                    },
                    sha,
                    comment,
                )
                guide_id, version, access = made["id"], made["current_version"], made["access"]
                changed = True
                log_writer.write(f"Created {guide.path} (version {version}, shared with {_who(access)})")
            else:
                guide_id, version, access = current["id"], current["current_version"], current["access"]
                wanted = guides.changes(guide, current)
                if "content" in wanted or "references" in wanted:
                    version = api.update(guide_id, guide.content, wanted.get("references"), sha, comment)[
                        "current_version"
                    ]
                meta = {k: wanted[k] for k in ("title", "description", "topic") if k in wanted}
                if meta:
                    api.update_metadata(guide_id, meta)
                if "access" in wanted:
                    api.set_access(guide_id, wanted["access"])
                    access = wanted["access"]
                changed = bool(wanted)
                if wanted:
                    log_writer.write(f"Updated {guide.path}: {guides.describe(wanted)} (version {version})")
                else:
                    log_writer.write(f"{guide.path} is up to date (version {version})")
        except RunError as e:
            log_writer.write(f"Couldn't publish {guide.path}: {e}")
            ok = False
            continue
        conn.execute(
            "insert into guides (environment_id, path, guide_id, title, topic, access, version, stated,"
            " published_sha, published_at, published_run_id)"
            " values (%(env)s, %(path)s, %(id)s, %(title)s, %(topic)s, %(access)s, %(version)s, %(stated)s,"
            " %(sha)s, now(), %(run)s)"
            " on conflict (environment_id, path) do update set title = excluded.title, topic = excluded.topic,"
            " access = excluded.access, version = excluded.version, stated = excluded.stated, missing_since = null,"
            " delete_requested_by = null, guide_id = excluded.guide_id,"
            " published_sha = case when %(changed)s or guides.guide_id <> excluded.guide_id"
            "   then excluded.published_sha else guides.published_sha end,"
            " published_at = case when %(changed)s or guides.guide_id <> excluded.guide_id"
            "   then excluded.published_at else guides.published_at end,"
            " published_run_id = case when %(changed)s or guides.guide_id <> excluded.guide_id"
            "   then excluded.published_run_id else guides.published_run_id end",
            {
                "env": env["id"],
                "path": guide.path,
                "id": str(guide_id),
                "title": guide.title,
                "topic": guide.topic,
                "access": access,
                "version": version,
                "stated": Jsonb(guides.stated(guide)),
                "sha": sha,
                "run": run["id"],
                "changed": changed,
            },
        )
    return ok


def _who(access: str) -> str:
    return "the organization" if access == "organization" else "its owner only"


def _delete(conn: Conn, api: Any, env: dict[str, Any], found: list[guides.Guide], log_writer) -> bool:
    """Delete the guides a person asked to, which are no longer in the repository."""
    ok = True
    paths = [g.path for g in found]
    for row in conn.execute(
        "select g.*, u.display_name as requested_by_name from guides g"
        " left join users u on u.id = g.delete_requested_by"
        " where g.environment_id = %s and g.missing_since is not null and g.delete_requested_by is not null"
        " and not (g.path = any(%s)) order by g.path",
        (env["id"], paths),
    ).fetchall():
        try:
            api.delete(row["guide_id"])
        except RunError as e:
            if not _gone(e):
                log_writer.write(f"Couldn't delete {row['path']} from MotherDuck: {e}")
                ok = False
                continue
        conn.execute("delete from guides where id = %s", (row["id"],))
        log_writer.write(
            f"Deleted {row['path']} ({row['title']}) from MotherDuck, as {row['requested_by_name'] or 'someone'}"
            " asked."
        )
    return ok


def _missing(conn: Conn, env: dict[str, Any], found: list[guides.Guide], log_writer: process.RunLog) -> None:
    """Mark guides that are no longer in the repository. They stay in MotherDuck until a person deletes them."""
    for row in conn.execute(
        "update guides set missing_since = coalesce(missing_since, now())"
        " where environment_id = %s and not (path = any(%s)) and missing_since is null returning path",
        (env["id"], [g.path for g in found]),
    ).fetchall():
        log_writer.write(
            f"{row['path']} is no longer in {env['guides_dir']}/. It stays in MotherDuck until someone deletes"
            " it from this environment's page."
        )
