"""Answering Validate buttons, on a thread of the worker's own.

It also creates databases in people's own accounts, with their own tokens (see personal_tokens.py).

A connection's check signs in to MotherDuck with its token; the GitHub App's signs in as the app. Both take a few
seconds, so they don't wait behind a run on the main loop. A check asked for again while it runs is run again, and
the older answer is dropped rather than written over the newer request.
"""

import logging
import threading
from typing import Any

from psycopg.types.json import Jsonb

from duckbuild import checks, github
from duckbuild.db import Conn
from duckbuild.reconcile import quote
from duckbuild.worker.errors import RunError

log = logging.getLogger(__name__)


def check_connections(worker: Any, conn: Conn) -> int:
    """Check every connection waiting for one. Returns how many."""
    conn.execute(
        "update connections set check_started_at = null, checked_at = now(), check_error = %s"
        f" where check_started_at < now() - interval '{checks.STALE_AFTER}'",
        (checks.STOPPED,),
    )
    done = 0
    while row := conn.execute(
        "update connections set check_requested_at = null, check_started_at = now() where id = ("
        "  select id from connections where check_requested_at is not null and check_started_at is null"
        "  order by check_requested_at limit 1 for update skip locked"
        ") returning id, username"
    ).fetchone():
        done += 1
        found: dict[str, Any] | None = None
        try:
            token = worker._connection_token(conn, row["id"])
            found = worker.check_account(token, worker.settings.work_dir)
            error = checks.account_mismatch(found["user"], row["username"])
        except RunError as e:
            error = str(e)
        except Exception as e:
            log.exception("Checking connection %s failed unexpectedly", row["id"])
            error = f"Internal error: {type(e).__name__}"
        # Asked again while this ran (a new token, say): leave the answer to the next check.
        conn.execute(
            "update connections set check_started_at = null, checked_at = case when check_requested_at is null"
            " then now() else checked_at end,"
            " checked_as = case when check_requested_at is null then %(user)s else checked_as end,"
            " checked_databases = case when check_requested_at is null then %(databases)s else checked_databases end,"
            " checked_shares = case when check_requested_at is null then %(shares)s else checked_shares end,"
            " check_error = case when check_requested_at is null then %(error)s else check_error end"
            " where id = %(id)s",
            {
                "id": row["id"],
                "user": found["user"] if found else None,
                "databases": found["databases"] if found else None,
                "shares": found["shares"] if found else None,
                "error": error,
            },
        )
    return done


def answer_token_requests(worker: Any, conn: Conn) -> int:
    """Sign in with each personal token waiting, and create the databases asked for. Returns how many."""
    conn.execute(
        "update motherduck_token_requests set finished_at = now(), error = %s"
        f" where finished_at is null and started_at < now() - interval '{checks.STALE_AFTER}'",
        ("The worker doing this stopped responding. Try again.",),
    )
    done = 0
    while row := conn.execute(
        "update motherduck_token_requests r set started_at = now() from motherduck_tokens t, secrets s"
        " where t.id = r.token_id and s.id = t.secret_id and r.id = ("
        "  select id from motherduck_token_requests where started_at is null and finished_at is null"
        "  order by id limit 1 for update skip locked"
        ") returning r.id, r.databases, s.sealed"
    ).fetchone():
        done += 1
        user = error = None
        try:
            token = worker._open_token(row)
            user = worker.check_account(token, worker.settings.work_dir)["user"]
            if row["databases"]:
                worker.run_statements(
                    token,
                    [f"create database if not exists {quote(d)}" for d in row["databases"]],
                    worker.settings.work_dir,
                )
        except RunError as e:
            error = str(e).replace(" as the connection's account", "")
        except Exception as e:
            log.exception("Personal token request %s failed unexpectedly", row["id"])
            error = f"Internal error: {type(e).__name__}"
        conn.execute(
            "update motherduck_token_requests set finished_at = now(), signed_in_as = %s, error = %s where id = %s",
            (user, error, row["id"]),
        )
    return done


def github_check(worker: Any, conn: Conn) -> list[dict[str, Any]]:
    """What the GitHub check found."""
    config = worker.github_config(conn)
    app = config.app
    if app is None:
        return [
            checks.finding("App", False, "The worker couldn't open the app's private key. Save it again.")
        ]
    try:
        info = app.app_info()
    except github.GitHubError as e:
        reason = (
            "GitHub didn't accept the app ID and private key together. Check the ID, or generate a new key."
            if e.status == 401
            else str(e)
        )
        return [checks.finding("App", False, reason)]
    try:
        hook = app.hook_config()
    except github.GitHubError:
        hook = None
    repos: dict[str, dict[str, Any] | str] = {}
    for project in conn.execute("select repo_url from projects order by lower(name)").fetchall():
        repo = github.repo_full_name(project["repo_url"])
        if repo is None or repo in repos:
            continue
        try:
            repos[repo] = app.installation(repo)
        except github.GitHubError as e:
            repos[repo] = checks.NOT_INSTALLED if e.status == 404 else str(e)
    state = conn.execute("select github_webhook_secret_id is not null as secret_set from instance").fetchone()
    # Only deliveries since the secret was made say anything about it.
    last = conn.execute(
        "select d.status, d.note from webhook_deliveries d, instance i join secrets s"
        " on s.id = i.github_webhook_secret_id"
        " where d.status <> 'pending' and d.received_at >= s.created_at order by d.id desc limit 1"
    ).fetchone()
    return checks.github_findings(
        info,
        hook,
        f"{worker.settings.base_url}/webhooks/github",
        bool(state and state["secret_set"]),
        last,
        repos,
    )


def check_github(worker: Any, conn: Conn) -> bool:
    """Check the GitHub App if someone asked. Returns whether it did."""
    conn.execute(
        "update instance set github_check_started_at = null, github_checked_at = now(), github_check = %s"
        f" where github_check_started_at < now() - interval '{checks.STALE_AFTER}'",
        (Jsonb([checks.finding("App", False, checks.STOPPED)]),),
    )
    claimed = conn.execute(
        "update instance set github_check_requested_at = null, github_check_started_at = now()"
        " where github_check_requested_at is not null and github_check_started_at is null returning 1"
    ).fetchone()
    if not claimed:
        return False
    try:
        found = github_check(worker, conn)
    except Exception as e:
        log.exception("Checking the GitHub App failed unexpectedly")
        found = [checks.finding("App", False, f"Internal error: {type(e).__name__}")]
    conn.execute(
        "update instance set github_check_started_at = null,"
        " github_checked_at = case when github_check_requested_at is null then now() else github_checked_at end,"
        " github_check = case when github_check_requested_at is null then %s else github_check end",
        (Jsonb(found),),
    )
    return True


def repo_public(worker: Any, repo: str) -> bool | None:
    """Whether GitHub shows a repository to anyone: True, False for one it hides (private, or gone), None if it
    didn't say. Asked without signing in, so the GitHub App's installation doesn't change the answer."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "duckbuild"}
    try:
        status, data, _ = worker.github_transport(
            "GET", f"{worker.settings.github_api_url}/repos/{repo}", headers, None
        )
    except github.GitHubError:
        return None
    if status == 404:
        return False
    if status == 200 and isinstance(data, dict):
        return not data.get("private", False)
    return None


def check_repositories(worker: Any, conn: Conn) -> int:
    """See whether each project repository waiting for it is public. Returns how many."""
    done = 0
    while row := conn.execute(
        "update projects set repo_check_requested_at = null where id = ("
        "  select id from projects where repo_check_requested_at is not null"
        "  order by repo_check_requested_at limit 1 for update skip locked"
        ") returning id, repo_url"
    ).fetchone():
        done += 1
        repo = github.repo_full_name(row["repo_url"])
        public = repo_public(worker, repo) if repo else None
        # A repository GitHub didn't answer for keeps what it was last known to be.
        conn.execute(
            "update projects set repo_public = coalesce(%s, repo_public), repo_checked_at = now() where id = %s",
            (public, row["id"]),
        )
    return done


def answer_pending(worker: Any) -> int:
    with worker.connect() as conn:
        return (
            check_connections(worker, conn)
            + answer_token_requests(worker, conn)
            + check_repositories(worker, conn)
            + int(check_github(worker, conn))
        )


def serve(worker: Any, stop: threading.Event | None = None) -> None:
    """Answer checks as they're asked for, until `stop` is set."""
    while stop is None or not stop.is_set():
        try:
            with worker.connect() as listener:
                listener.execute(f"listen {checks.NOTIFY_CHANNEL}")
                while stop is None or not stop.is_set():
                    answer_pending(worker)
                    for _ in listener.notifies(timeout=5.0, stop_after=1):
                        pass
        except Exception:
            log.exception("Answering Validate checks failed; retrying shortly")
            if stop is not None and stop.wait(5):
                return
            if stop is None:
                threading.Event().wait(5)
