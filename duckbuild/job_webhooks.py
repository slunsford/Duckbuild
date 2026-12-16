"""Webhooks called when a job's run finishes, such as a BI tool's deploy hook.

A webhook belongs to an environment, so it's set up once, and each of the environment's jobs chooses which of
them it calls: a full build and a merge build can share one deploy hook. Every finished run of the job calls the webhooks that fire on its outcome: unlike alert email, this isn't a
state change, since a deploy hook should run after every successful build. Cancelled runs and pull request
runs call nothing. The worker POSTs a JSON summary of the run to each URL, retrying network errors, rate limits
and server errors with backoff for up to 24 hours. URLs are sealed, because a deploy hook's URL is its key.
"""

import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from duckbuild import runs, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

WHEN = {"success": "On Success", "failure": "On Failure", "finished": "Always"}
FIRES = {
    "success": ("success",),
    "failure": ("failed", "error", "blocked"),
    "finished": ("success", "failed", "error", "blocked"),
}
BACKOFF_MINUTES = (1, 5, 15, 60, 240)
EXPIRE_AFTER = timedelta(hours=24)
LEASE = timedelta(minutes=5)
TIMEOUT_SECONDS = 15
MAX_URL = 2048


class WebhookError(ValueError):
    pass


def check_url(value: str) -> str:
    """The URL as given, if a webhook can call it: HTTPS, with a host and no credentials in it."""
    url = value.strip()
    if not url:
        raise WebhookError("Paste the webhook's URL.")
    if len(url) > MAX_URL:
        raise WebhookError("That URL is too long.")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise WebhookError("That isn't a URL.") from None
    if parts.scheme != "https":
        raise WebhookError("Use an https:// URL.")
    if not parts.hostname:
        raise WebhookError("That URL has no host.")
    if parts.username or parts.password:
        raise WebhookError("Leave the user name and password out of the URL.")
    if any(c.isspace() for c in url):
        raise WebhookError("That URL has spaces in it.")
    return url


def host(url: str) -> str:
    return urlsplit(url).hostname or ""


# Queueing


def on_run_finished(conn: Conn, run_id: int, base_url: str) -> int:
    """Queue a call to each of the run's job's webhooks that fires on its outcome. Returns how many were queued."""
    run = conn.execute(
        "select r.id, r.number, r.status::text as status, r.trigger, r.git_ref, r.git_sha, r.queued_at, r.started_at,"
        " r.finished_at, r.error, r.pr_number, r.job_id, j.name as job_name, e.slug as environment_slug,"
        " e.name as environment_name, p.slug as project_slug, p.name as project_name"
        " from runs r join jobs j on j.id = r.job_id join environments e on e.id = r.environment_id"
        " join projects p on p.id = e.project_id where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None or run["pr_number"] is not None:
        return 0
    hooks = [
        h
        for h in conn.execute(
            "select h.id, h.fires_on::text as fires_on from job_webhooks l join webhooks h on h.id = l.webhook_id"
            " join jobs j on j.id = l.job_id where l.job_id = %s and h.environment_id = j.environment_id"
            " order by h.id",
            (run["job_id"],),
        ).fetchall()
        if run["status"] in FIRES[h["fires_on"]]
    ]
    if not hooks:
        return 0
    body = payload(run, base_url)
    for h in hooks:
        conn.execute(
            "insert into webhook_calls (webhook_id, run_id, payload) values (%s, %s, %s) on conflict do nothing",
            (h["id"], run["id"], Jsonb(body)),
        )
    return len(hooks)


def payload(run: dict[str, Any], base_url: str) -> dict[str, Any]:
    """What a webhook receives: the run, its job, environment and project, and a link to the run."""

    def moment(value: datetime | None) -> str | None:
        return value.astimezone(UTC).isoformat() if value else None

    return {
        "event": "run.finished",
        "status": run["status"],
        "run": {
            "number": run["number"],
            "url": base_url + runs.path(run["project_slug"], run["number"]),
            "status": run["status"],
            "trigger": run["trigger"],
            "git_ref": run["git_ref"],
            "git_sha": run["git_sha"],
            "queued_at": moment(run["queued_at"]),
            "started_at": moment(run["started_at"]),
            "finished_at": moment(run["finished_at"]),
            "error": run["error"],
        },
        "job": {"id": run["job_id"], "name": run["job_name"]},
        "environment": {"slug": run["environment_slug"], "name": run["environment_name"]},
        "project": {"slug": run["project_slug"], "name": run["project_name"]},
    }


# Calling


@dataclass(frozen=True)
class CallResult:
    outcome: str  # sent, failed (a 4xx that a retry won't change), retry
    status: int | None = None
    detail: str | None = None


type Caller = Callable[..., CallResult]


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirected POST would arrive as a GET without its body, so a redirect is reported, not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_opener = urllib.request.build_opener(_NoRedirects())


def http_call(*, url: str, body: bytes, call_id: int) -> CallResult:
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "duckbuild",
            # The same on every attempt, so a receiver can tell a retry from a new run.
            "X-Duckbuild-Delivery": str(call_id),
        },
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return CallResult("sent", response.status)
    except urllib.error.HTTPError as e:
        return classify(e.code)
    except OSError as e:
        return CallResult("retry", None, f"Couldn't reach it: {e}")


def classify(status: int) -> CallResult:
    if 300 <= status < 400:
        return CallResult(
            "failed", status, f"It answered with a redirect ({status}). Use the URL it redirects to."
        )
    if status in (408, 425, 429) or status >= 500:
        return CallResult("retry", status, f"It answered {status}.")
    return CallResult("failed", status, f"It answered {status}.")


def deliver_pending(conn: Conn, settings: Settings, call: Caller = http_call, limit: int = 50) -> int:
    """Make the calls that are due. Returns how many were attempted."""
    now = datetime.now(UTC)
    claimed = conn.execute(
        "update webhook_calls c set next_attempt_at = %s, attempts = attempts + 1"
        " where c.id in (select id from webhook_calls where status = 'pending' and next_attempt_at <= %s"
        "                order by next_attempt_at limit %s for update skip locked)"
        " returning c.id, c.attempts, c.payload, c.created_at,"
        " (select h.url_sealed from webhooks h where h.id = c.webhook_id) as url_sealed",
        (now + LEASE, now, limit),
    ).fetchall()
    for c in claimed:
        if now - c["created_at"] > EXPIRE_AFTER:
            _settle(conn, c["id"], "failed", None, "Not delivered within 24 hours; dropped as stale.")
            continue
        if not settings.secrets_private_key:
            _retry(
                conn,
                c,
                None,
                "This process has no DUCKBUILD_SECRETS_PRIVATE_KEY, so it can't open the URL.",
            )
            continue
        try:
            url = sealing.open_sealed(settings.secrets_private_key, bytes(c["url_sealed"]))
        except Exception:
            _settle(
                conn,
                c["id"],
                "failed",
                None,
                "The URL couldn't be opened. Was the key pair changed? Add it again.",
            )
            continue
        result = call(url=url, body=json.dumps(c["payload"]).encode(), call_id=c["id"])
        if result.outcome == "sent":
            conn.execute(
                "update webhook_calls set status = 'sent', sent_at = now(), response_status = %s, last_error = null"
                " where id = %s",
                (result.status, c["id"]),
            )
        elif result.outcome == "failed":
            log.warning("Webhook call %s failed: %s", c["id"], result.detail)
            _settle(conn, c["id"], "failed", result.status, result.detail)
        else:
            _retry(conn, c, result.status, result.detail or "Unknown error")
    return len(claimed)


def _settle(conn: Conn, call_id: int, status: str, response: int | None, error: str | None) -> None:
    conn.execute(
        "update webhook_calls set status = %s, response_status = %s, last_error = %s where id = %s",
        (status, response, error, call_id),
    )


def _retry(conn: Conn, call: dict[str, Any], response: int | None, error: str) -> None:
    wait = BACKOFF_MINUTES[min(call["attempts"], len(BACKOFF_MINUTES)) - 1]
    conn.execute(
        "update webhook_calls set response_status = %s, last_error = %s,"
        " next_attempt_at = now() + make_interval(mins => %s) where id = %s",
        (response, error, wait, call["id"]),
    )
