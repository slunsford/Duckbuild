"""Acting on GitHub webhooks, in the worker.

The web app only stores a delivery as it arrived: it can't read the webhook secret. Here the worker opens
the secret, checks the signature, and only then looks at what the delivery says.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from duckbuild import ci, gitevents, reruns
from duckbuild.db import Conn
from duckbuild.github import GitHubApp, GitHubError, repo_full_name, verify_signature

log = logging.getLogger(__name__)

BATCH = 20
# Events the receiver keeps; the rest are answered and forgotten.
EVENTS = {"ping", "pull_request", "push", "release", "check_run", "check_suite"}
# GitHub sends these to every app that writes checks, for each check's every change. Only its Re-run buttons matter.
CHECK_EVENTS = {"check_run", "check_suite"}

# GitHub sends a delivery again only within three days of the first try.
REDELIVER_WITHIN = timedelta(days=3)
# A delivery tried this recently may still be on its way, so it's left for the next sweep.
SETTLE = timedelta(minutes=1)
# Each sweep reaches back this far before the last one, so a delivery that was settling then is seen now.
OVERLAP = timedelta(minutes=10)
# GitHub's own try and three more.
MOST_TRIES = 4


@dataclass
class GitHubConfig:
    """What the worker can open: the webhook secret, and the app it signs in as, when it's set up."""

    webhook_secret: str | None
    app: GitHubApp | None
    base_url: str


def prune(conn: Conn) -> None:
    """Forget old deliveries: forged ones after a day, the rest after two weeks."""
    conn.execute(
        "delete from webhook_deliveries where received_at < now() - interval '14 days'"
        " or (status = 'rejected' and received_at < now() - interval '1 day')"
    )


def process(conn: Conn, load_config) -> int:
    """Handle pending deliveries. `load_config` opens the secrets, and is only called if there are any."""
    handled = 0
    with conn.transaction():
        rows = conn.execute(
            "select id, event, signature, body from webhook_deliveries where status = 'pending'"
            " order by id limit %s for update skip locked",
            (BATCH,),
        ).fetchall()
        if not rows:
            return 0
        config: GitHubConfig = load_config(conn)
        projects = conn.execute("select id, name, repo_url from projects order by id").fetchall()
        for row in rows:
            try:
                with conn.transaction():  # A savepoint: a delivery that fails leaves no half-queued runs.
                    status, note = handle(conn, config, projects, row)
            except Exception as e:
                log.exception("Webhook delivery %s failed", row["id"])
                status, note = "failed", f"{type(e).__name__}: {e}"[:300]
            conn.execute(
                "update webhook_deliveries set status = %s, note = %s, processed_at = now() where id = %s",
                (status, note, row["id"]),
            )
            handled += 1
    return handled


def handle(
    conn: Conn, config: GitHubConfig, projects: list[dict[str, Any]], row: dict[str, Any]
) -> tuple[str, str]:
    if not config.webhook_secret:
        return "rejected", "The webhook secret isn't set."
    if not verify_signature(config.webhook_secret, bytes(row["body"]), row["signature"]):
        return "rejected", "The signature doesn't match the webhook secret."
    if row["event"] == "ping":
        return "done", "Ping received: the signature matches."
    payload = json.loads(bytes(row["body"]))
    if row["event"] not in EVENTS:
        return "ignored", f"Nothing uses {row['event']} events."
    named = ((payload.get("repository") or {}).get("full_name") or "").lower()
    # Several projects can build from one repository, e.g. a dbt project in each directory.
    matching = [p for p in projects if named and repo_full_name(p["repo_url"]) == named]
    if not matching:
        return "ignored", f"No project builds from {named or 'that repository'}."
    results = []
    for project in matching:
        if row["event"] == "pull_request":
            result = ci.Dispatcher(conn, config.app, project["id"], named, config.base_url).pull_request(
                payload
            )
        elif row["event"] in CHECK_EVENTS:
            result = rerequested(conn, config, project["id"], named, row["event"], payload)
        elif row["event"] == "push":
            result = gitevents.push(conn, project["id"], payload)
        else:
            result = gitevents.release(conn, project["id"], payload)
        results.append((project, result))
    status = "done" if any(r[0] == "done" for _, r in results) else "ignored"
    if len(results) == 1:
        return results[0][1]
    return status, " ".join(f"{p['name']}: {r[1]}" for p, r in results)


def rerequested(
    conn: Conn, config: GitHubConfig, project_id: int, repo: str, event: str, payload: dict[str, Any]
) -> tuple[str, str]:
    """Someone pressed Re-run on one of a pull request's checks, or on all of them. A paused job stays paused."""
    if payload.get("action") != "rerequested":
        return "ignored", f"Nothing to do for {payload.get('action')}."
    by_check = event == "check_run"
    found = conn.execute(
        "select r.id from runs r left join jobs j on j.id = r.job_id"
        " where r.project_id = %s and r.pr_number is not null and (j.id is null or j.enabled)"
        f" and {'r.check_run_id' if by_check else 'r.pr_sha'} = %s order by r.id for update of r",
        (project_id, payload["check_run"]["id"] if by_check else payload["check_suite"]["head_sha"]),
    ).fetchall()
    started = []
    for run in found:
        if reruns.blocker(conn, run["id"]) is None:
            started.append(reruns.start(conn, run["id"], None))
    if config.app is not None:
        reporter = ci.Reporter(conn, config.app, project_id, repo, config.base_url)
        for run_id in started:
            reporter.queued(run_id)
    if not started:
        return "ignored", "Re-run asked for on GitHub, but there's no run to start again."
    return "done", f"Re-run asked for on GitHub: queued {len(started)} run{'s' if len(started) != 1 else ''}."


def redeliver_missed(conn: Conn, app: GitHubApp, host: str, now: datetime) -> int:
    """Have GitHub send again the deliveries that never reached the web app, as while an update restarts it.

    GitHub doesn't try a failed delivery again on its own. A delivery whose every try failed, that the web app never
    stored and that something here would act on is sent again, a few times at most. The same delivery id comes
    back, so one that arrived after all is still handled once. Returns how many were sent again.
    """
    swept = conn.execute("select webhooks_swept_at from instance").fetchone()
    assert swept is not None
    # A little short of GitHub's limit, so a delivery still in range when listed is when it's sent again.
    since = max(swept["webhooks_swept_at"] - OVERLAP, now - REDELIVER_WITHIN + timedelta(hours=1))
    # Instances can share an app, such as a deployed one and a development server: only the one its webhook goes
    # to sends them again, since another never had them.
    hooked = (urlsplit(app.hook_config().get("url") or "").hostname or "").lower()
    if hooked != host.lower():
        conn.execute("update instance set webhooks_swept_at = %s", (now,))
        return 0
    tries: dict[str, list[dict[str, Any]]] = {}
    for delivery in app.hook_deliveries(since):
        tries.setdefault(delivery["guid"], []).append(delivery)
    stored = {
        row["delivery_id"]
        for row in conn.execute(
            "select delivery_id from webhook_deliveries where delivery_id = any(%s)", (list(tries),)
        ).fetchall()
    }
    missed = []
    # Oldest first, so events arrive in the order they happened.
    for guid, made in sorted(tries.items(), key=lambda t: min(d["id"] for d in t[1])):
        first = min(made, key=lambda d: d["id"])
        if not (
            guid in stored
            or any(200 <= (d.get("status_code") or 0) < 300 for d in made)
            or not wanted(first)
            or len(made) >= MOST_TRIES
            or max(datetime.fromisoformat(d["delivered_at"]) for d in made) > now - SETTLE
        ):
            missed.append(first)
    sent = 0
    for delivery in without_older_pushes(conn, app, missed, since):
        try:
            app.redeliver(delivery["id"])
        except GitHubError as e:
            # Past GitHub's limit, or gone: the rest still go.
            log.warning(
                "Couldn't have GitHub send %s delivery %s again: %s", delivery["event"], delivery["guid"], e
            )
            continue
        log.info(
            "Had GitHub send %s delivery %s again; it failed with %s",
            delivery["event"],
            delivery["guid"],
            delivery.get("status"),
        )
        sent += 1
    conn.execute("update instance set webhooks_swept_at = %s", (now,))
    return sent


def without_older_pushes(
    conn: Conn, app: GitHubApp, missed: list[dict[str, Any]], since: datetime
) -> list[dict[str, Any]]:
    """The missed deliveries less each push that a later one to the same branch or tag covers.

    A run that a push starts builds the newest commit when it starts, so after several pushes to a branch only the
    last needs to arrive. A later push that did arrive covers the missed ones before it too.
    """
    pushed: dict[tuple[str, str], datetime] = {}  # When the latest push to each repository's ref was made.
    for row in conn.execute(
        "select body, received_at from webhook_deliveries where event = 'push' and received_at >= %s",
        (since,),
    ).fetchall():
        key = push_ref(json.loads(bytes(row["body"])))
        if key and row["received_at"] > pushed.get(key, since):
            pushed[key] = row["received_at"]
    refs: dict[str, tuple[str, str] | None] = {}
    for delivery in missed:
        if delivery["event"] != "push":
            continue
        try:
            # The list of deliveries doesn't say what was pushed, so each missed push is read on its own.
            payload = (app.hook_delivery(delivery["id"]).get("request") or {}).get("payload") or {}
        except GitHubError as e:
            log.warning("Couldn't read push delivery %s, so it's sent again: %s", delivery["guid"], e)
            payload = {}
        key = refs[delivery["guid"]] = push_ref(payload)
        made = datetime.fromisoformat(delivery["delivered_at"])
        if key and made > pushed.get(key, since):
            pushed[key] = made
    kept = []
    for delivery in missed:
        key = refs.get(delivery["guid"])
        if key and pushed.get(key, since) > datetime.fromisoformat(delivery["delivered_at"]):
            log.info(
                "Not sending push delivery %s again: a later push to %s covers it", delivery["guid"], key[1]
            )
            continue
        kept.append(delivery)
    return kept


def push_ref(payload: dict[str, Any]) -> tuple[str, str] | None:
    """The repository and ref a push moved, or None if it doesn't say."""
    repo = ((payload.get("repository") or {}).get("full_name") or "").lower()
    ref = payload.get("ref") or ""
    return (repo, ref) if repo and ref else None


def wanted(delivery: dict[str, Any]) -> bool:
    """Whether a delivery is one the worker acts on: a ping proves nothing now, and of check events only Re-run counts."""
    event = delivery.get("event")
    if event not in EVENTS or event == "ping":
        return False
    return event not in CHECK_EVENTS or delivery.get("action") == "rerequested"
