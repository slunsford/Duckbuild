"""A pull request's guides and dives, published as previews by a CI job's Publish Guides and Publish Dives steps.

A preview is published to the CI job's environment's account, titled after the pull request so it can't be mistaken
for the real one, and shared only with the roles and users that environment's databases are shared with: the people
who can read its data are the ones reviewing its pull requests. A later commit updates the same previews, and closing
the pull request deletes them (see Worker.execute_cleanup).

Before publishing, the step checks every guide or dive as a publish would, and says what publishing the commit would
change in the environment that publishes them on a merge or release, compared with what it last published. A problem
publishes nothing and fails the step.
"""

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duckbuild import branding, dives, guides, steps
from duckbuild.db import Conn
from duckbuild.worker import dives as dive_work
from duckbuild.worker import guides as guide_work
from duckbuild.worker import process
from duckbuild.worker.errors import RunError

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

# MotherDuck's pages for a guide and a dive: its title as a slug, then its id.
GUIDE_URL = "https://app.motherduck.com/guides/{slug}-{id}"
DIVE_URL = "https://app.motherduck.com/dives/{slug}-{id}"


def title(number: int, name: str) -> str:
    return f"PR #{number} · {name}"


def url(kind: str, motherduck_id: Any, name: str) -> str:
    """Its page in MotherDuck, from its id and the title it has there."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (GUIDE_URL if kind == "guide" else DIVE_URL).format(slug=slug, id=motherduck_id)


def grantees(conn: Conn, env: dict[str, Any]) -> list[tuple[str, str]]:
    """Who a preview is shared with: the roles and users the environment's databases are shared with, by its kept
    shares' grants."""
    rows = conn.execute(
        "select distinct g.grantee_type, g.grantee from share_grants g join environment_shares s on s.id = g.share_id"
        " where s.environment_id = %s and s.removed_at is null order by g.grantee_type, g.grantee",
        (env["id"],),
    ).fetchall()
    return [(r["grantee_type"], r["grantee"]) for r in rows]


def _who(shared: list[tuple[str, str]]) -> str:
    return ", ".join(f"{kind} {name}" for kind, name in shared)


def _shipping(conn: Conn, env: dict[str, Any], kind: str) -> dict[str, Any] | None:
    """The environment that publishes these on a merge or release, to compare with: the CI job's own, if it does,
    otherwise the project's first."""
    from duckbuild.worker.main import ENVIRONMENT_FOR_RUN

    row = conn.execute(
        "select e.id from environments e where e.project_id = %s and exists (select 1 from jobs j"
        " where j.environment_id = e.id and j.enabled and j.on_merges_and_releases"
        " and j.steps @> jsonb_build_array(jsonb_build_object('kind', %s::text)))"
        " order by e.id = %s desc, e.id limit 1",
        (env["project_id"], kind, env["id"]),
    ).fetchone()
    return conn.execute(ENVIRONMENT_FOR_RUN, (row["id"],)).fetchone() if row else None


def _kept(conn: Conn, env: dict[str, Any], number: int, kind: str) -> dict[str, dict[str, Any]]:
    return {
        r["path"]: r
        for r in conn.execute(
            "select * from pull_request_previews where environment_id = %s and pr_number = %s and kind = %s",
            (env["id"], number, kind),
        ).fetchall()
    }


def _keep(
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    kind: str,
    path: str,
    motherduck_id: Any,
    name: str,
    version: int,
) -> None:
    conn.execute(
        "insert into pull_request_previews (project_id, pr_number, environment_id, kind, path, motherduck_id, title,"
        " version, run_id) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
        " on conflict (environment_id, pr_number, kind, path) do update set motherduck_id = excluded.motherduck_id,"
        " title = excluded.title, version = excluded.version, run_id = excluded.run_id, updated_at = now()",
        (
            env["project_id"],
            run["pr_number"],
            env["id"],
            kind,
            path,
            str(motherduck_id),
            name,
            version,
            run["id"],
        ),
    )


def _forget(conn: Conn, row: dict[str, Any]) -> None:
    conn.execute("delete from pull_request_previews where id = %s", (row["id"],))


def _gone(error: RunError) -> bool:
    return guide_work._gone(error) or dive_work._gone(error)


def _report_changes(
    log_writer: process.RunLog, report: dict[str, Any], shipping: dict[str, Any] | None, noun: str
) -> None:
    if shipping is None:
        log_writer.write(
            f"No environment publishes {noun}s on a merge or release, so there's nothing to compare with."
        )
        return
    if report["changes"]:
        log_writer.write(
            f"Compared with what {shipping['name']} last published, publishing this commit would:"
        )
        for change in report["changes"]:
            log_writer.write(f"  {change['path']}: {guides.change_words(change)}")
    else:
        log_writer.write(f"Publishing this commit would change nothing {shipping['name']} has published.")


def publish_guides(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    log_writer: process.RunLog,
) -> str:
    """A CI job's Publish Guides step: check the pull request's guides, say what publishing them would change, and
    publish them as previews. Returns the step's status."""
    number = run["pr_number"]
    found, problems = guides.scan(checkout, env["guides_dir"])
    log_writer.write(
        f"Found {len(found)} guide{'s' if len(found) != 1 else ''} in {env['guides_dir']}/ at {sha[:12]}."
    )
    for problem in problems:
        log_writer.write(f"Couldn't read {problem}")
    for guide in found:
        for note in guide.notes:
            log_writer.write(f"{guide.path}: {note}")
    shipping = _shipping(conn, env, steps.PUBLISH_GUIDES)
    report: dict[str, Any] = {"problems": problems, "changes": [], "unchanged": 0}
    if shipping is not None:
        published = conn.execute(
            "select path, guide_id, title, stated, missing_since from guides where environment_id = %s",
            (shipping["id"],),
        ).fetchall()
        looked_up = guide_work._look_up(worker, conn, shipping, found, published, log_writer)
        report |= guides.compare(found, published, looked_up)
        report["environment"] = shipping["name"]
    _report_changes(log_writer, report, shipping, "guide")
    if problems:
        conn.execute("update runs set guides_report = %s where id = %s", (Jsonb(report), run["id"]))
        log_writer.write("Didn't publish any previews: every guide has to be right before any is.")
        return "failed"

    shared = grantees(conn, env)
    kept = _kept(conn, env, number, "guide")
    ok = True
    previews: list[dict[str, Any]] = []
    unshared: list[str] = []
    with worker.guide_api(token, worker.settings.work_dir) as api:
        ids: dict[str, str] = {path: str(row["motherduck_id"]) for path, row in kept.items()}
        # Make the missing ones first, so a guide's mention of another preview references it.
        made: set[str] = set()
        for guide in found:
            row = kept.get(guide.path)
            if row is not None:
                try:
                    api.get(row["motherduck_id"])
                    continue
                except RunError as e:
                    if not _gone(e):
                        log_writer.write(f"Couldn't publish a preview of {guide.path}: {e}")
                        ok = False
                        ids.pop(guide.path, None)
                        continue
            try:
                created = api.create(
                    {
                        "title": title(number, guide.title),
                        "topic": guide.topic,
                        "description": guide.description,
                        "access": "user",
                        "content": guide.content,
                        "references": guide.references,
                    },
                    sha,
                    guides.change_comment(branding.instance_name(conn), sha),
                )
            except RunError as e:
                log_writer.write(f"Couldn't publish a preview of {guide.path}: {e}")
                ok = False
                ids.pop(guide.path, None)
                continue
            ids[guide.path] = str(created["id"])
            made.add(guide.path)
        for guide in found:
            if guide.path not in ids:
                continue
            guide_id = ids[guide.path]
            try:
                version = api.update(
                    guide_id,
                    guide.content,
                    guides.with_mentions(guide, ids) or [],
                    sha,
                    guides.change_comment(branding.instance_name(conn), sha),
                )["current_version"]
                api.update_metadata(
                    guide_id,
                    {
                        "title": title(number, guide.title),
                        "description": guide.description or "",
                        "topic": guide.topic or "",
                    },
                )
            except RunError as e:
                log_writer.write(f"Couldn't publish a preview of {guide.path}: {e}")
                ok = False
                continue
            _keep(conn, run, env, "guide", guide.path, guide_id, guide.title, version)
            previews.append(
                {
                    "path": guide.path,
                    "title": guide.title,
                    "url": url("guide", guide_id, title(number, guide.title)),
                }
            )
            log_writer.write(
                f"{'Published' if guide.path in made else 'Updated'} the preview of {guide.path}:"
                f" {url('guide', guide_id, title(number, guide.title))}"
            )
            if shared and not _share(api, guide_id, shared, guide.path, env, log_writer):
                unshared.append(guide.path)
        ok = _remove_left(conn, api, kept, {g.path for g in found}, "guide", log_writer) and ok
    _say_shared(log_writer, env, shared, previews, unshared, "guide")
    report["previews"] = previews
    conn.execute("update runs set guides_report = %s where id = %s", (Jsonb(report), run["id"]))
    failed = any(c["change"] == "error" for c in report["changes"])
    return "success" if ok and not failed else "failed"


def publish_dives(
    worker: Worker,
    conn: Conn,
    run: dict[str, Any],
    env: dict[str, Any],
    checkout: Path,
    sha: str,
    token: str,
    log_writer: process.RunLog,
) -> str:
    """A CI job's Publish Dives step: check the pull request's dives, say what publishing them would change, and
    publish them as previews, which read the data each names. Returns the step's status."""
    number = run["pr_number"]
    found, problems = dives.scan(checkout, env["dives_dir"])
    log_writer.write(
        f"Found {len(found)} dive{'s' if len(found) != 1 else ''} in {env['dives_dir']}/ at {sha[:12]}."
    )
    for problem in problems:
        log_writer.write(f"Couldn't read {problem}")
    notes = [f"{d.path}: {note}" for d in found for note in d.notes]
    for note in notes:
        log_writer.write(note)
    shipping = _shipping(conn, env, steps.PUBLISH_DIVES)
    report: dict[str, Any] = {
        "problems": problems,
        "notes": notes,
        "unshared": dive_work._unshared(found),
        "changes": [],
        "unchanged": 0,
    }
    if shipping is not None:
        published = conn.execute(
            "select path, dive_id, title, stated, missing_since from dives where environment_id = %s",
            (shipping["id"],),
        ).fetchall()
        looked_up = dive_work._look_up(worker, conn, shipping, found, published, log_writer)
        report |= dives.compare(found, published, looked_up)
        report["environment"] = shipping["name"]
    _report_changes(log_writer, report, shipping, "dive")
    if problems:
        conn.execute("update runs set dives_report = %s where id = %s", (Jsonb(report), run["id"]))
        log_writer.write("Didn't publish any previews: every dive has to be right before any is.")
        return "failed"

    shared = grantees(conn, env)
    kept = _kept(conn, env, number, "dive")
    ok = True
    previews: list[dict[str, Any]] = []
    unshared: list[str] = []
    with worker.dive_api(token, worker.settings.work_dir) as api:
        for dive in found:
            row = kept.get(dive.path)
            name = title(number, dive.title)
            try:
                dive_id = None
                if row is not None:
                    try:
                        api.get(row["motherduck_id"])
                        dive_id = row["motherduck_id"]
                    except RunError as e:
                        if not _gone(e):
                            raise
                if dive_id is None:
                    created = api.create(name, dive.description or "", dive.content, dive.resources)
                    dive_id, version = created["id"], created["current_version"]
                    # Whatever the organization's default for new dives, a preview is for its reviewers only.
                    api.set_access(dive_id, "owner")
                    verb = "Published"
                else:
                    version = api.update(
                        dive_id,
                        dive.content,
                        dive.resources,
                        guides.change_comment(branding.instance_name(conn), sha),
                    )
                    api.update_metadata(dive_id, {"title": name, "description": dive.description or ""})
                    verb = "Updated"
            except RunError as e:
                log_writer.write(f"Couldn't publish a preview of {dive.path}: {e}")
                ok = False
                continue
            _keep(conn, run, env, "dive", dive.path, dive_id, dive.title, version)
            previews.append({"path": dive.path, "title": dive.title, "url": url("dive", dive_id, name)})
            log_writer.write(f"{verb} the preview of {dive.path}: {url('dive', dive_id, name)}")
            if shared and not _share(api, dive_id, shared, dive.path, env, log_writer):
                unshared.append(dive.path)
        ok = _remove_left(conn, api, kept, {d.path for d in found}, "dive", log_writer) and ok
    _say_shared(log_writer, env, shared, previews, unshared, "dive")
    report["previews"] = previews
    conn.execute("update runs set dives_report = %s where id = %s", (Jsonb(report), run["id"]))
    failed = any(c["change"] == "error" for c in report["changes"])
    return "success" if ok and not failed else "failed"


def _remove_left(
    conn: Conn,
    api: Any,
    kept: dict[str, dict[str, Any]],
    here: set[str],
    kind: str,
    log_writer: process.RunLog,
) -> bool:
    """Delete the previews of what this commit no longer has."""
    ok = True
    for path, row in kept.items():
        if path in here:
            continue
        if not delete(conn, api, row, log_writer):
            ok = False
        else:
            log_writer.write(f"Deleted the preview of {path}: it's no longer in the pull request.")
    return ok


def delete(conn: Conn, api: Any, row: dict[str, Any], log_writer: process.RunLog) -> bool:
    """Delete one preview from MotherDuck, and forget it. Returns whether it's gone."""
    try:
        api.delete(row["motherduck_id"])
    except RunError as e:
        if not _gone(e):
            log_writer.write(f"Couldn't delete the preview of {row['path']}: {e}")
            return False
    _forget(conn, row)
    return True


def _share(
    api: Any,
    motherduck_id: Any,
    shared: list[tuple[str, str]],
    path: str,
    env: dict[str, Any],
    log_writer: process.RunLog,
) -> bool:
    """Share a preview with the environment's grantees. A preview that can't be shared stays private to the account,
    which isn't a reason to fail the step: some MotherDuck clients can't parse the GRANT statement. Returns whether
    it's shared."""
    try:
        api.grant(motherduck_id, shared)
    except RunError as e:
        log_writer.write(
            f"Couldn't share the preview of {path} with {_who(shared)}, so only {env['username']} can open it: {e}"
        )
        return False
    return True


def _say_shared(
    log_writer: process.RunLog,
    env: dict[str, Any],
    shared: list[tuple[str, str]],
    previews: list[Any],
    unshared: list[str],
    noun: str,
) -> None:
    if not previews or (shared and len(unshared) == len(previews)):
        return
    if shared:
        log_writer.write(f"Previews are shared with {_who(shared)}, as {env['name']}'s databases are.")
    else:
        log_writer.write(
            f"{env['name']}'s databases aren't shared with any role or user, so only {env['username']} can open these"
            f" {noun} previews. Share a database of {env['name']}'s with the people who review its pull requests."
        )
