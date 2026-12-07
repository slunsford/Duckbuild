"""Sessions, roles and the one-time setup code."""

import hashlib
import hmac
import secrets
from datetime import timedelta
from typing import Any

from duckbuild import audit
from duckbuild.db import Conn

SESSION_COOKIE = "duckbuild_session"
SESSION_LIFETIME = timedelta(days=14)
INVITE_LIFETIME = timedelta(days=7)

ROLES = ("viewer", "operator", "admin")

# No 0/O or 1/I, so a code read from a log can be typed without guessing.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def has_role(user: dict[str, Any] | None, role: str) -> bool:
    return user is not None and ROLES.index(user["role"]) >= ROLES.index(role)


# Setup code


def new_setup_code() -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(16))
    return "-".join(raw[i : i + 4] for i in range(0, 16, 4))


def _normalize_code(code: str) -> str:
    return "".join(c for c in code.upper() if c.isalnum())


def ensure_setup_code(conn: Conn) -> str | None:
    """If setup isn't done, store a fresh one-time code and return it for the log.

    Every start issues a new code, so a code from an earlier log stops working.
    """
    row = conn.execute("select setup_done_at from instance for update").fetchone()
    if row is None or row["setup_done_at"] is not None:
        return None
    code = new_setup_code()
    conn.execute("update instance set setup_code_hash = %s", (token_hash(_normalize_code(code)),))
    return code


def check_setup_code(conn: Conn, code: str) -> bool:
    row = conn.execute("select setup_code_hash, setup_done_at from instance").fetchone()
    if row is None or row["setup_done_at"] is not None or row["setup_code_hash"] is None:
        return False
    return hmac.compare_digest(bytes(row["setup_code_hash"]), token_hash(_normalize_code(code)))


def setup_done(conn: Conn) -> bool:
    row = conn.execute("select setup_done_at from instance").fetchone()
    return row is not None and row["setup_done_at"] is not None


# Sessions


def create_session(conn: Conn, user_id: int) -> str:
    token = new_token()
    conn.execute(
        "insert into sessions (token_hash, user_id, expires_at) values (%s, %s, now() + %s)",
        (token_hash(token), user_id, SESSION_LIFETIME),
    )
    return token


def user_for_session(conn: Conn, token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    return conn.execute(
        "select u.id, u.email, u.display_name, u.role::text as role, u.photo_version"
        " from sessions s join users u on u.id = s.user_id"
        " where s.token_hash = %s and s.expires_at > now() and u.disabled_at is null",
        (token_hash(token),),
    ).fetchone()


def end_session(conn: Conn, token: str | None) -> None:
    if token:
        conn.execute("delete from sessions where token_hash = %s", (token_hash(token),))


# Invites


def create_invite(conn: Conn, email: str, role: str, invited_by: int) -> str:
    token = new_token()
    conn.execute(
        "insert into invites (token_hash, email, role, invited_by, expires_at)"
        " values (%s, %s, %s, %s, now() + %s)",
        (token_hash(token), email, role, invited_by, INVITE_LIFETIME),
    )
    return token


def open_invite(conn: Conn, token: str, *, lock: bool = False) -> dict[str, Any] | None:
    sql = (
        "select token_hash, email, role::text as role from invites"
        " where token_hash = %s and accepted_at is null and expires_at > now()"
    )
    if lock:
        sql += " for update"
    return conn.execute(sql, (token_hash(token),)).fetchone()


# Leaving single sign-on

RECOVERY_LIFETIME = timedelta(hours=1)


def use_passkeys(conn: Conn, base_url: str, host: str) -> list[tuple[str, str]]:
    """Switch sign-in back to passkeys. If no admin could then sign in, return a one-time link for each admin
    without a passkey for this host, as (email, url), to add one to their account. Older unused links for them stop
    working."""
    conn.execute("update instance set sign_in_method = 'passkeys'")
    audit.record(conn, None, "sign_in.method", "instance", None, {"method": "passkeys", "via": "cli"})
    admins = conn.execute(
        "select id, email, exists (select 1 from passkeys p where p.user_id = u.id and p.rp_id = %s) as has_passkey"
        " from users u where kind = 'person' and role = 'admin' and disabled_at is null order by id",
        (host,),
    ).fetchall()
    if any(a["has_passkey"] for a in admins):
        return []
    links = []
    for admin in admins:
        token = new_token()
        conn.execute("delete from passkey_recoveries where user_id = %s and used_at is null", (admin["id"],))
        conn.execute(
            "insert into passkey_recoveries (token_hash, user_id, expires_at) values (%s, %s, now() + %s)",
            (token_hash(token), admin["id"], RECOVERY_LIFETIME),
        )
        audit.record(conn, None, "passkey.recovery_link", "user", admin["id"], {"via": "cli"})
        links.append((admin["email"], f"{base_url}/recover/{token}"))
    return links


def open_recovery(conn: Conn, token: str, *, lock: bool = False) -> dict[str, Any] | None:
    sql = (
        "select r.token_hash, u.id as user_id, u.email, u.display_name, u.webauthn_id from passkey_recoveries r"
        " join users u on u.id = r.user_id"
        " where r.token_hash = %s and r.used_at is null and r.expires_at > now() and u.disabled_at is null"
    )
    if lock:
        sql += " for update of r"
    return conn.execute(sql, (token_hash(token),)).fetchone()
