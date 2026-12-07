"""Keeping each project's semantic layer ready to query: its read-only token, and the share it reads through.

For every connection a semantic layer runs as, the worker mints a read-scaling token from the connection's own
(it can only read, and lasts a day at most) and seals it to the semantic service's public key, so only that service
can open it. A new one is minted well before the old one expires, and as soon as the connection's token is rotated.

When a semantic layer reads as another connection than its environment's, the worker also keeps the share it reads
through: after each build, it sets the share's filter (only the semantic models' tables and columns, when that's
chosen) as the database's owner, and attaches the share to the other connection's account under the database's
name. Reconcile creates the share and grants it; nothing here drops anything.
"""

import hashlib
import json
import logging
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from duckbuild import audit, sealing, semantic
from duckbuild.db import Conn
from duckbuild.worker.artifacts import run_artifacts_dir
from duckbuild.worker.errors import RunError

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

log = logging.getLogger(__name__)

MINT_URL = "https://api.motherduck.com/v1/tokens/short-lived"
# How often the worker looks, and how long before a check with nothing new is repeated.
EVERY_SECONDS = 30
RECHECK = "30 minutes"
RETRY = "5 minutes"
# Mint a new token when the current one has less than this left.
RENEW_WITHIN = "6 hours"
# Read-scaling tokens, which make every query read-only on MotherDuck's side, come with these plans only.
NEEDS_PLAN = "Read-only tokens need a MotherDuck Business or Enterprise plan."
# A read-scaling token can't mint another, and MotherDuck words that as a missing authorization.
NEEDS_FULL_TOKEN = (
    "The connection's token may be a read scaling token, which can't make others:"
    " give it the service account's read/write token."
)


def _refused(said: str) -> str:
    """Why a 403 from the mint endpoint, in MotherDuck's words, with the likely cause."""
    lowered = said.lower()
    if "authorization" in lowered or "read scaling" in lowered or "read_scaling" in lowered:
        hint = NEEDS_FULL_TOKEN
    elif "plan" in lowered or not said:
        hint = NEEDS_PLAN
    else:
        hint = ""
    message = "MotherDuck refused to make a read-only token for this connection" + (
        f": {said.rstrip('.')}." if said else "."
    )
    return f"{message} {hint}".strip()


def mint_read_token(token: str) -> tuple[str, datetime]:
    """A read-scaling token for the token's own account, and when it expires. Needs no admin rights."""
    request = urllib.request.Request(
        MINT_URL,
        data=json.dumps({"token_type": "read_scaling"}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.load(response)
    except urllib.error.HTTPError as e:
        said = _said(e)
        if e.code == 403:
            raise RunError(_refused(said)) from None
        raise RunError(
            f"MotherDuck refused to make a read-only token ({e.code} {e.reason})"
            + (f": {said}" if said else ".")
        ) from None
    except (urllib.error.URLError, OSError) as e:
        raise RunError(f"Couldn't reach MotherDuck to make a read-only token: {e}") from None
    expires = datetime.fromisoformat(body["expire_at"].replace("Z", "+00:00"))
    return body["token"], expires


def _said(error: urllib.error.HTTPError) -> str:
    """MotherDuck's own explanation from an error response, if it gave one."""
    try:
        text = error.read(2000).decode(errors="replace").strip()
    except OSError:
        return ""
    try:
        body = json.loads(text)
    except ValueError:
        return text[:300]
    if isinstance(body, dict):
        for key in ("message", "error", "detail"):
            value = body.get(key)
            if isinstance(value, dict):
                value = value.get("message")
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    return text[:300]


def refresh_tokens(worker: Worker, conn: Conn) -> None:
    """Mint read-only tokens for the connections semantic layers use that need one, and forget the rest."""
    conn.execute(
        "delete from semantic_tokens where connection_id not in"
        " (select semantic_connection_id from projects where semantic_environment_id is not null"
        "  and semantic_connection_id is not null)"
    )
    due = conn.execute(
        "select distinct c.id, c.name, c.token_secret_id, s.sealed from projects p"
        " join connections c on c.id = p.semantic_connection_id"
        " left join secrets s on s.id = c.token_secret_id"
        " left join semantic_tokens t on t.connection_id = c.id"
        " where p.semantic_environment_id is not null and ("
        "  t.connection_id is null"
        "  or (t.sealed is not null and (t.minted_from is distinct from c.token_secret_id"
        f"      or t.expires_at < now() + interval '{RENEW_WITHIN}'))"
        f"  or (t.sealed is null and (t.minted_from is distinct from c.token_secret_id"
        f"      or t.error_at < now() - interval '{RETRY}')))"
    ).fetchall()
    for row in due:
        try:
            if not worker.settings.semantic_public_key:
                raise RunError(
                    "The worker has no DUCKBUILD_SEMANTIC_PUBLIC_KEY to seal read-only tokens to."
                    " Run duckbuild keygen and set the semantic key pair."
                )
            full = worker._open_token({"sealed": row["sealed"]})
            read_only, expires = worker.mint_read_token(full)
            sealed = sealing.seal(worker.settings.semantic_public_key, read_only)
        except RunError as e:
            log.warning("No read-only token for connection %s: %s", row["name"], e)
            conn.execute(
                "insert into semantic_tokens (connection_id, error, error_at, minted_from)"
                " values (%s, %s, now(), %s) on conflict (connection_id) do update"
                " set error = excluded.error, error_at = now(),"
                # Which token failed, so a rotation retries at once; a good token from before keeps its own.
                " minted_from = case when semantic_tokens.sealed is null then excluded.minted_from"
                "  else semantic_tokens.minted_from end",
                (row["id"], str(e), row["token_secret_id"]),
            )
            continue
        conn.execute(
            "insert into semantic_tokens (connection_id, sealed, minted_from, expires_at, minted_at)"
            " values (%s, %s, %s, %s, now())"
            " on conflict (connection_id) do update set sealed = excluded.sealed,"
            " minted_from = excluded.minted_from, expires_at = excluded.expires_at, minted_at = now(),"
            " error = null, error_at = null",
            (row["id"], sealed, row["token_secret_id"], expires),
        )
        log.info("Made a read-only token for connection %s, until %s", row["name"], expires.isoformat())


def _fingerprint(s: dict[str, Any], run_id: int | None, share: dict[str, Any] | None) -> str:
    """What a check depends on: the settings, the build and the share. A change means checking again."""
    parts = [
        s["semantic_environment_id"],
        s["semantic_connection_id"],
        s["semantic_tables"],
        s["target_database"],
        run_id,
        share and share["name"],
        share and share["url"],
    ]
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:16]


def check_shares(worker: Worker, conn: Conn) -> None:
    """For each semantic layer that reads through a share: filter it after a new build, and attach it."""
    projects = conn.execute(
        "select p.id, p.slug from projects p where p.semantic_environment_id is not null"
        " and p.semantic_connection_id is not null"
    ).fetchall()
    conn.execute(
        "delete from semantic_status where project_id not in (select id from projects"
        " where semantic_environment_id is not null and semantic_connection_id is not null)"
    )
    for project in projects:
        semantic.ensure_share(conn, project["id"])
        s = semantic.settings_for(conn, project["id"])
        state = conn.execute(
            "select run_id from environment_state where environment_id = %s", (s["semantic_environment_id"],)
        ).fetchone()
        run_id = state["run_id"] if state else None
        share = conn.execute(
            "select * from environment_shares where environment_id = %s and for_semantic and removed_at is null",
            (s["semantic_environment_id"],),
        ).fetchone()
        fingerprint = _fingerprint(s, run_id, share)
        last = conn.execute(
            "select fingerprint, problems, checked_at > now() - %s::interval as fresh,"
            " checked_at > now() - %s::interval as recent from semantic_status where project_id = %s",
            (RECHECK, RETRY, project["id"]),
        ).fetchone()
        if (
            last
            and last["fingerprint"] == fingerprint
            and (last["fresh"] if not last["problems"] else last["recent"])
        ):
            continue
        problems = _check(worker, conn, s, run_id, share) if s["through_share"] else []
        conn.execute(
            "insert into semantic_status (project_id, checked_at, fingerprint, problems)"
            " values (%s, now(), %s, %s) on conflict (project_id) do update"
            " set checked_at = now(), fingerprint = excluded.fingerprint, problems = excluded.problems",
            (project["id"], fingerprint, problems),
        )


def _check(
    worker: Worker, conn: Conn, s: dict[str, Any], run_id: int | None, share: dict[str, Any] | None
) -> list[str]:
    """Filter and attach one project's semantic share. Returns what stands in the way, as sentences."""
    assert share is not None
    problems: list[str] = []
    pattern: list[str] | None = None
    columns: dict[str, set[str] | None] = {}
    if s["semantic_tables"] == "semantic_models":
        path = run_artifacts_dir(worker.settings.artifacts_dir, run_id or 0) / "semantic_manifest.json"
        if run_id is None or not path.is_file():
            return [
                f"{s['environment_name']} has no build with a semantic manifest yet, so the share isn't filtered."
            ]
        pattern, columns, outside = semantic.wanted_filter(json.loads(path.read_text()), s["target_database"])
        problems += [
            f"{r} is in another database, so the semantic layer can't read it through the share."
            for r in outside
        ]
    owner = conn.execute(
        "select e.name, sec.sealed from environments e join connections c on c.id = e.connection_id"
        " left join secrets sec on sec.id = c.token_secret_id where e.id = %s",
        (s["semantic_environment_id"],),
    ).fetchone()
    try:
        result = worker.sync_semantic_share(
            worker._open_token({"sealed": owner["sealed"] if owner else None}),
            share["name"],
            s["target_database"],
            pattern,
            columns,
            worker.settings.work_dir,
        )
    except RunError as e:
        return [*problems, str(e)]
    problems += result["problems"]
    # Recorded so reconcile creates the share filtered, and restates the filter if it replaces it.
    views = result["views"] if pattern is not None else None
    if share["include_pattern"] != pattern or (share["secure_views"] or None) != (views or None):
        conn.execute(
            "update environment_shares set include_pattern = %s, secure_views = %s where id = %s",
            (pattern, Jsonb(views) if views else None, share["id"]),
        )
    if result["changed"]:
        audit.record(
            conn,
            None,
            "semantic.share_filter",
            "share",
            share["name"],
            {"changes": result["changed"], "tables": pattern, "views": views},
        )
    if not result["exists"]:
        return [
            *problems,
            f"The share {share['name']} doesn't exist yet. Apply the project's reconcile plan to create and grant it.",
        ]
    reader = conn.execute(
        "select sec.sealed from connections c left join secrets sec on sec.id = c.token_secret_id where c.id = %s",
        (s["semantic_connection_id"],),
    ).fetchone()
    try:
        problem = worker.attach_semantic_share(
            worker._open_token({"sealed": reader["sealed"] if reader else None}),
            s["target_database"],
            share["name"],
            share["url"],
            worker.settings.work_dir,
        )
    except RunError as e:
        problem = str(e)
    if problem:
        problems.append(problem)
    return problems


_last_run = 0.0


def maintain(worker: Worker, force: bool = False) -> None:
    """Keep every semantic layer's token and share current. Runs at most every EVERY_SECONDS."""
    global _last_run
    if not force and time.monotonic() - _last_run < EVERY_SECONDS:
        return
    _last_run = time.monotonic()
    with worker.connect() as conn:
        refresh_tokens(worker, conn)
        check_shares(worker, conn)
