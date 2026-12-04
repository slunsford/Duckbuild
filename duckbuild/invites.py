"""Invite email: the link to accept an invite, sent by the worker through Resend.

Only a hash of an invite's token is stored, so the web app seals the link's token to the worker's key for the email. The
sealed copy is cleared once the email is sent or given up on.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from duckbuild import alerts, mail, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)


def can_email(instance: dict[str, Any], settings: Settings) -> bool:
    return bool(instance["resend_secret_id"] and instance["sender_address"] and settings.secrets_public_key)


def queue_email(conn: Conn, settings: Settings, token_hash: bytes, token: str) -> None:
    assert settings.secrets_public_key
    conn.execute(
        "update invites set sealed_token = %s, email_status = 'pending' where token_hash = %s",
        (sealing.seal(settings.secrets_public_key, token), token_hash),
    )


def message(
    instance: dict[str, Any], *, role: str, inviter: str | None, expires_at: datetime, link: str
) -> mail.Message:
    name = instance["name"]
    article = "an" if role[0] in "aeiou" else "a"
    invited = f"{inviter} invited you" if inviter else "You're invited"
    return mail.Message(
        kind="invite",
        instance_name=name,
        accent=instance["accent_color"],
        subject=f"Join {name}",
        headline=f"Join {name}",
        intro=f"{invited} to join {name} as {article} {role.capitalize()}.",
        link=link,
        link_label="Accept Invite",
        note=f"This link works once, until {expires_at.astimezone(UTC):%B %-d, %Y at %H:%M} UTC.",
    )


def deliver_pending(
    conn: Conn, settings: Settings, send: alerts.Sender = alerts.resend_send, limit: int = 50
) -> int:
    """Send the invites that are due. Returns how many were attempted."""
    now = datetime.now(UTC)
    claimed = conn.execute(
        "update invites i set email_next_attempt_at = %s, email_attempts = email_attempts + 1"
        " where i.token_hash in (select token_hash from invites where email_status = 'pending'"
        "   and accepted_at is null and email_next_attempt_at <= %s"
        "   order by email_next_attempt_at limit %s for update skip locked)"
        " returning i.token_hash, i.email, i.role::text as role, i.sealed_token, i.created_at, i.expires_at,"
        " i.email_attempts, (select u.display_name from users u where u.id = i.invited_by) as inviter",
        (now + alerts.LEASE, now, limit),
    ).fetchall()
    if not claimed:
        return 0

    instance = conn.execute("select name, accent_color from instance").fetchone()
    assert instance is not None
    config_error, api_key, sender = alerts.resend_config(conn, settings)
    for invite in claimed:
        if now - invite["created_at"] > alerts.EXPIRE_AFTER:
            _settle(conn, invite, "failed", "Not sent within 24 hours.")
            continue
        if not alerts.valid_email(invite["email"]):
            _settle(conn, invite, "dropped", "Not a valid email address.")
            continue
        if config_error:
            _retry(conn, invite, config_error)
            continue
        assert api_key and sender and settings.secrets_private_key
        try:
            token = sealing.open_sealed(settings.secrets_private_key, bytes(invite["sealed_token"]))
        except Exception:
            _settle(conn, invite, "failed", "The link couldn't be opened. Was the key pair changed?")
            continue
        email = message(
            instance,
            role=invite["role"],
            inviter=invite["inviter"],
            expires_at=invite["expires_at"],
            link=f"{settings.base_url}/invite/{token}",
        )
        text, html = mail.render(email)
        result = send(
            api_key=api_key,
            sender=sender,
            to=invite["email"],
            subject=email.subject,
            text=text,
            html=html,
            idempotency_key=f"duckbuild-invite-{bytes(invite['token_hash']).hex()}",
        )
        if result.outcome == "retry":
            _retry(conn, invite, result.detail or "Unknown error")
        else:
            if result.outcome == "dropped":
                log.warning("Dropping invite email to %s: %s", invite["email"], result.detail)
            _settle(conn, invite, result.outcome, result.detail)
    return len(claimed)


def _settle(conn: Conn, invite: dict[str, Any], status: str, error: str | None) -> None:
    conn.execute(
        "update invites set email_status = %s, email_error = %s, sealed_token = null where token_hash = %s",
        (status, error, invite["token_hash"]),
    )


def _retry(conn: Conn, invite: dict[str, Any], error: str) -> None:
    wait = alerts.BACKOFF_MINUTES[min(invite["email_attempts"], len(alerts.BACKOFF_MINUTES)) - 1]
    conn.execute(
        "update invites set email_error = %s, email_next_attempt_at = now() + make_interval(mins => %s)"
        " where token_hash = %s",
        (error, wait, invite["token_hash"]),
    )
