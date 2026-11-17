"""Acting on GitHub webhooks, in the worker.

The web app only stores a delivery as it arrived: it can't read the webhook secret. Here the worker opens
the secret, checks the signature, and only then looks at what the delivery says.
"""

import json
import logging
from dataclasses import dataclass
from typing import Any

from duck_wrangler import ci, gitevents
from duck_wrangler.db import Conn
from duck_wrangler.github import GitHubApp, repo_full_name, verify_signature

log = logging.getLogger(__name__)

BATCH = 20
# Events the receiver keeps; the rest are answered and forgotten.
EVENTS = {"ping", "pull_request", "push", "release"}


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
        repo_url = (conn.execute("select repo_url from instance").fetchone() or {}).get("repo_url")
        for row in rows:
            try:
                with conn.transaction():  # A savepoint: a delivery that fails leaves no half-queued runs.
                    status, note = handle(conn, config, repo_url, row)
            except Exception as e:
                log.exception("Webhook delivery %s failed", row["id"])
                status, note = "failed", f"{type(e).__name__}: {e}"[:300]
            conn.execute(
                "update webhook_deliveries set status = %s, note = %s, processed_at = now() where id = %s",
                (status, note, row["id"]),
            )
            handled += 1
    return handled


def handle(conn: Conn, config: GitHubConfig, repo_url: str | None, row: dict[str, Any]) -> tuple[str, str]:
    if not config.webhook_secret:
        return "rejected", "The webhook secret isn't set."
    if not verify_signature(config.webhook_secret, bytes(row["body"]), row["signature"]):
        return "rejected", "The signature doesn't match the webhook secret."
    if row["event"] == "ping":
        return "done", "Ping received: the signature matches."
    payload = json.loads(bytes(row["body"]))
    repo = repo_full_name(repo_url)
    named = ((payload.get("repository") or {}).get("full_name") or "").lower()
    if repo is None:
        return "ignored", "The instance's repository isn't on GitHub."
    if named != repo:
        return "ignored", f"For {named or 'another repository'}, not {repo}."
    if row["event"] == "pull_request":
        return ci.Dispatcher(conn, config.app, repo, config.base_url).pull_request(payload)
    if row["event"] == "push":
        return gitevents.push(conn, payload)
    if row["event"] == "release":
        return gitevents.release(conn, payload)
    return "ignored", f"Nothing uses {row['event']} events."
