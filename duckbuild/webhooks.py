"""Acting on GitHub webhooks, in the worker.

The web app only stores a delivery as it arrived: it can't read the webhook secret. Here the worker opens
the secret, checks the signature, and only then looks at what the delivery says.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any

from duckbuild import ci, gitevents, reruns
from duckbuild.db import Conn
from duckbuild.github import GitHubApp, repo_full_name, verify_signature

log = logging.getLogger(__name__)

BATCH = 20
# Events the receiver keeps; the rest are answered and forgotten.
EVENTS = {"ping", "pull_request", "push", "release", "check_run", "check_suite"}
# GitHub sends these to every app that writes checks, for each check's every change. Only its Re-run buttons matter.
CHECK_EVENTS = {"check_run", "check_suite"}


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
