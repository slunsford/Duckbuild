"""Publishing a guides environment's guides to MotherDuck, and checking a pull request's guides."""

import logging
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duckbuild import guides
from duckbuild.db import Conn
from duckbuild.worker import process
from duckbuild.worker.errors import RunError

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

log = logging.getLogger(__name__)


def publish(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Check every guide in the environment's guides directory, then publish each one that differs from
    MotherDuck, and delete the ones a person asked to."""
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
            tag = ref.removeprefix("tags/") if env["ref_kind"] in ("release", "prerelease", "tag") else None
            ok = _push(conn, api, env, run, sha, guides.change_comment(sha, tag), found, log_writer)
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
    token to publish nothing, so a pull request from a fork is checked too: reading files runs no code. For guides
    the environment has no record of, it asks MotherDuck what a publish would do, which only reads."""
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
        found, problems = guides.scan(checkout, env["guides_dir"])
        published = conn.execute(
            "select path, guide_id, title, stated, missing_since from guides where environment_id = %s",
            (env["id"],),
        ).fetchall()
        looked_up = _look_up(worker, conn, env, found, published, log_writer)
        report = {"problems": problems, **guides.compare(found, published, looked_up)}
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


@dataclass
class Target:
    """The MotherDuck guide a file publishes to. how is record (the one this environment published), adopt (the
    one its id names), take_over (one the account already has under the same topic and title), again (the one it
    published is gone, so it's created again), create, or error (it can't be published, and error says why)."""

    how: str
    guide_id: str | None = None
    current: dict[str, Any] | None = None
    error: str | None = None


def _targets(
    conn: Conn, api: Any, env: dict[str, Any], found: list[guides.Guide], only: set[str] | None = None
) -> dict[str, Target]:
    """Where each guide (or each one in `only`, by path) publishes to, with MotherDuck's current version of it."""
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
    # A guide is never taken over by title when it's another environment's, this one's, or a file's id names it.
    claimed = theirs | {str(r["guide_id"]) for r in ours.values()} | {g.guide_id for g in found if g.guide_id}
    me: str | None = None
    listed: dict[str | None, list[dict[str, Any]]] = {}
    out: dict[str, Target] = {}
    for guide in found:
        if only is not None and guide.path not in only:
            continue
        row = ours.get(guide.path)
        try:
            if guide.guide_id:
                if guide.guide_id in theirs:
                    raise RunError(
                        f"Its id is guide {guide.guide_id}, which another environment publishing as"
                        f" {env['service_account']} already publishes."
                    )
                try:
                    current = api.get(guide.guide_id)
                except RunError as e:
                    if not _gone(e):
                        raise
                    raise RunError(
                        f"MotherDuck has no guide {guide.guide_id} that {env['service_account']} can see. Take the"
                        " id out to publish it as a new guide."
                    ) from None
                same = row is not None and str(row["guide_id"]).lower() == guide.guide_id
                out[guide.path] = Target("record" if same else "adopt", guide.guide_id, current)
                continue
            if row:
                try:
                    out[guide.path] = Target("record", str(row["guide_id"]), api.get(row["guide_id"]))
                except RunError as e:
                    if not _gone(e):
                        raise
                    out[guide.path] = Target("again")
                continue
            # A guide the account already has under the same topic and title, for example one written by hand
            # before, is taken over rather than duplicated.
            if me is None:
                me = api.whoami()
            if guide.topic not in listed:
                listed[guide.topic] = api.list_guides(guide.topic)
            matches = [
                g
                for g in listed[guide.topic]
                if g["title"] == guide.title and g["owner_name"] == me and str(g["id"]) not in claimed
            ]
            if len(matches) > 1:
                raise RunError(
                    f"{env['service_account']} has {len(matches)} guides called {guide.title} in"
                    f" {guide.topic or 'no topic'} ({', '.join(str(g['id']) for g in matches)}). Set its id to the"
                    " one to publish to."
                )
            if matches:
                guide_id = str(matches[0]["id"])
                claimed.add(guide_id)
                out[guide.path] = Target("take_over", guide_id, api.get(guide_id))
            else:
                out[guide.path] = Target("create")
        except RunError as e:
            out[guide.path] = Target("error", error=str(e))
    return out


def _look_up(
    worker: Worker,
    conn: Conn,
    env: dict[str, Any],
    found: list[guides.Guide],
    published: list[dict[str, Any]],
    log_writer: process.RunLog,
) -> dict[str, dict[str, Any] | None] | None:
    """What a publish would do to each guide the environment has no record of, as compare takes it, or None when
    MotherDuck couldn't be asked. Only reads."""
    ask = {g.path for g in guides.unrecorded(found, published)}
    if not ask:
        return {}
    try:
        token = worker._open_token(env)
        log_writer.secrets.append(token)
        with worker.guide_api(token, worker.settings.work_dir) as api:
            targets = _targets(conn, api, env, found, ask)
    except Exception as e:
        log_writer.write(f"Couldn't ask MotherDuck about the guides {env['name']} hasn't published yet: {e}")
        return None
    ids = {path: t.guide_id for path, t in targets.items() if t.guide_id}
    ids |= {r["path"]: str(r["guide_id"]) for r in published if r.get("guide_id") and r["path"] not in ids}
    ids |= {g.path: g.guide_id for g in found if g.guide_id}
    out: dict[str, dict[str, Any] | None] = {}
    for guide in found:
        target = targets.get(guide.path)
        if target is None:
            continue
        if target.how == "error":
            out[guide.path] = {"change": "error", "error": target.error}
        elif target.current is None:
            out[guide.path] = {"change": "new"}
        else:
            current = target.current
            refs = guides.with_mentions(guide, ids, guides.normal_references(current.get("references")))
            wanted = guides.changes(guide, current, refs)
            fields = [k for k in guides.STATED_FIELDS if k in wanted]
            if target.how == "record":
                out[guide.path] = {"change": "changed", "fields": fields} if fields else None
            else:
                out[guide.path] = {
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
    found: list[guides.Guide],
    log_writer: process.RunLog,
) -> bool:
    ok = True
    targets = _targets(conn, api, env, found)
    ids = {path: t.guide_id for path, t in targets.items() if t.guide_id}
    # What each guide created here was created with: its references and access.
    created: dict[str, tuple[list[dict[str, str]] | None, str]] = {}

    def record(guide: guides.Guide, guide_id: Any, access: str, version: int, changed: bool) -> None:
        _record(conn, env, run, sha, guide, guide_id, access, version, changed)

    # New guides first, so a guide that mentions one references it in this same publish.
    for guide in found:
        for note in guide.notes:
            log_writer.write(f"{guide.path}: {note}")
        target = targets[guide.path]
        if target.how == "error":
            log_writer.write(f"Couldn't publish {guide.path}: {target.error}")
            ok = False
        elif target.how == "again":
            log_writer.write(f"{guide.path} is no longer in MotherDuck; publishing it again.")
        elif target.how == "take_over":
            log_writer.write(
                f"Taking over {guide.path}: {env['service_account']} already has a guide called {guide.title} in"
                " MotherDuck."
            )
        elif target.how == "adopt":
            assert target.current is not None
            log_writer.write(
                f"Adopting {guide.path}: its id is {target.current['title']} in MotherDuck (version"
                f" {target.current['current_version']})."
            )
        if target.how not in ("create", "again"):
            continue
        try:
            refs = guides.with_mentions(guide, ids)
            made = api.create(
                {
                    "title": guide.title,
                    "topic": guide.topic,
                    "description": guide.description,
                    "access": guide.access or guides.DEFAULT_ACCESS,
                    "content": guide.content,
                    "references": refs,
                },
                sha,
                comment,
            )
        except RunError as e:
            log_writer.write(f"Couldn't publish {guide.path}: {e}")
            target.how = "error"
            ok = False
            continue
        target.guide_id = ids[guide.path] = str(made["id"])
        created[guide.path] = (refs, made["access"])
        log_writer.write(
            f"Created {guide.path} (version {made['current_version']}, shared with {_who(made['access'])})"
        )
        record(guide, made["id"], made["access"], made["current_version"], True)

    for guide in found:
        target = targets[guide.path]
        if target.how == "error" or target.guide_id is None:
            continue
        try:
            if guide.path in created:
                # Created above: only a mention of a guide created after it is left to add.
                sent, access = created[guide.path]
                refs = guides.with_mentions(guide, ids)
                if guides.reference_keys(refs or []) == guides.reference_keys(sent or []):
                    continue
                version = api.update(target.guide_id, guide.content, refs, sha, comment)["current_version"]
                log_writer.write(f"Updated {guide.path}: references (version {version})")
                record(guide, target.guide_id, access, version, True)
                continue
            current = target.current
            assert current is not None
            guide_id, version, access = current["id"], current["current_version"], current["access"]
            refs = guides.with_mentions(guide, ids, guides.normal_references(current.get("references")))
            wanted = guides.changes(guide, current, refs)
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
            if wanted:
                log_writer.write(f"Updated {guide.path}: {guides.describe(wanted)} (version {version})")
            else:
                log_writer.write(f"{guide.path} is up to date (version {version})")
        except RunError as e:
            log_writer.write(f"Couldn't publish {guide.path}: {e}")
            ok = False
            continue
        record(guide, guide_id, access, version, bool(wanted))
    return ok


def _record(
    conn: Conn,
    env: dict[str, Any],
    run: dict[str, Any],
    sha: str,
    guide: guides.Guide,
    guide_id: Any,
    access: str,
    version: int,
    changed: bool,
) -> None:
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
