"""Service accounts: accounts for apps and automation, such as a BI tool querying metrics or CI starting a job.

Only an admin makes and manages them. A service account has a name and a role, like a person, but no email address
and no passkey, so it never signs in: it acts only through its API tokens, which its role caps as a person's role caps
theirs. Disabling it ends every one of its tokens at once. It's a row in `users`, so whatever it does is credited to
it by name wherever a person's actions are.
"""

import os
from typing import Any

from psycopg import errors

from duckbuild import audit, auth
from duckbuild.db import Conn

NAME_MAX = 80


def validate(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    values = {"name": (form.get("name") or "").strip(), "role": form.get("role") or ""}
    errs: dict[str, str] = {}
    if not 1 <= len(values["name"]) <= NAME_MAX:
        errs["name"] = f"Name it, in up to {NAME_MAX} characters, e.g. BI Dashboards."
    if values["role"] not in auth.ROLES:
        errs["role"] = "Choose a role."
    return values, errs


def list_all(conn: Conn) -> list[dict[str, Any]]:
    """Every service account, enabled first, with how many live tokens it holds and when one was last used."""
    return conn.execute(
        "select u.id, u.display_name as name, u.role::text as role, u.created_at, u.disabled_at,"
        " (select count(*) from api_tokens t where t.user_id = u.id and t.revoked_at is null"
        "   and (t.expires_at is null or t.expires_at > now())) as token_count,"
        " (select max(t.last_used_at) from api_tokens t where t.user_id = u.id) as last_used_at"
        " from users u where u.kind = 'service' order by u.disabled_at nulls first, lower(u.display_name)"
    ).fetchall()


def get(conn: Conn, account_id: int) -> dict[str, Any] | None:
    return conn.execute(
        "select id, display_name as name, role::text as role, created_at, disabled_at from users"
        " where id = %s and kind = 'service'",
        (account_id,),
    ).fetchone()


def create(conn: Conn, actor_id: int, values: dict[str, Any]) -> dict[str, Any] | None:
    """Make a service account. None when another has the name."""
    try:
        with conn.transaction():
            row = conn.execute(
                "insert into users (kind, display_name, role, webauthn_id) values ('service', %s, %s, %s)"
                " returning id",
                (values["name"], values["role"], os.urandom(32)),
            ).fetchone()
    except errors.UniqueViolation:
        return None
    assert row is not None
    audit.record(
        conn,
        actor_id,
        "service_account.create",
        "user",
        row["id"],
        {"name": values["name"], "role": values["role"]},
    )
    return get(conn, row["id"])


def update(conn: Conn, actor_id: int, account: dict[str, Any], values: dict[str, Any]) -> bool:
    """Rename it or change its role. False when another has the name."""
    try:
        with conn.transaction():
            conn.execute(
                "update users set display_name = %s, role = %s where id = %s",
                (values["name"], values["role"], account["id"]),
            )
    except errors.UniqueViolation:
        return False
    changed = {k: {"from": account[k], "to": values[k]} for k in ("name", "role") if account[k] != values[k]}
    if changed:
        audit.record(conn, actor_id, "service_account.update", "user", account["id"], changed)
    return True


def set_disabled(conn: Conn, actor_id: int, account: dict[str, Any], disabled: bool) -> None:
    """Disabling ends its tokens until it's enabled again; they aren't revoked."""
    conn.execute(
        "update users set disabled_at = case when %s then coalesce(disabled_at, now()) end where id = %s",
        (disabled, account["id"]),
    )
    audit.record(
        conn,
        actor_id,
        "service_account.disable" if disabled else "service_account.enable",
        "user",
        account["id"],
    )
