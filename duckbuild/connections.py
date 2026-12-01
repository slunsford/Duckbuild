"""Connections: a MotherDuck service account and its token, shared by environments across projects.

The token is sealed to the worker's public key when it's saved, so the web app can store it but never read it.
"""

from typing import Any

from psycopg import errors

from duckbuild import audit, checks, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

FIELDS = ("name", "organization", "service_account")
MISSING_KEY = "Tokens can't be saved: DUCKBUILD_SECRETS_PUBLIC_KEY isn't set on the web service."


def validate(form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    values: dict[str, Any] = {k: (form.get(k) or "").strip() for k in FIELDS}
    errs: dict[str, str] = {}
    if not 1 <= len(values["name"]) <= 60:
        errs["name"] = "Between 1 and 60 characters."
    if len(values["organization"]) > 60:
        errs["organization"] = "At most 60 characters."
    values["organization"] = values["organization"] or None
    if not 1 <= len(values["service_account"]) <= 100:
        errs["service_account"] = "Required, up to 100 characters."
    return values, errs


def token_problem(settings: Settings, token: str) -> str | None:
    """Why a submitted token can't be saved, checked before anything else is. Blank means no change."""
    return None if not token.strip() or settings.secrets_public_key else MISSING_KEY


def create(
    conn: Conn, settings: Settings, user_id: int, values: dict[str, Any], token: str
) -> dict[str, Any] | None:
    """Add a connection, with its token if one was given. None if another connection has the name."""
    try:
        with conn.transaction():
            row = conn.execute(
                "insert into connections (name, organization, service_account) values (%s, %s, %s) returning *",
                [values[k] for k in FIELDS],
            ).fetchone()
    except errors.UniqueViolation:
        return None
    assert row is not None
    audit.record(conn, user_id, "connection.create", "connection", row["id"], values)
    set_token(conn, settings, user_id, row, token)
    return row


def set_token(conn: Conn, settings: Settings, user_id: int, connection: dict[str, Any], token: str) -> None:
    """Seal a token and point the connection at it, replacing the old one. Blank leaves it alone."""
    token = token.strip()
    if not token:
        return
    assert settings.secrets_public_key
    secret = conn.execute(
        "insert into secrets (purpose, sealed, hint, created_by) values (%s, %s, %s, %s) returning id",
        (
            f"motherduck_token:connection:{connection['id']}",
            sealing.seal(settings.secrets_public_key, token),
            sealing.hint(token),
            user_id,
        ),
    ).fetchone()
    assert secret is not None
    old = conn.execute(
        "select token_secret_id from connections where id = %s", (connection["id"],)
    ).fetchone()
    conn.execute(
        "update connections set token_secret_id = %s, updated_at = now() where id = %s",
        (secret["id"], connection["id"]),
    )
    if old and old["token_secret_id"]:
        conn.execute("delete from secrets where id = %s", (old["token_secret_id"],))
    audit.record(conn, user_id, "connection.token.set", "connection", connection["id"])
    checks.request_connection(conn, connection["id"])
