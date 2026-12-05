"""WebAuthn ceremonies for registering and signing in with passkeys.

A ceremony's challenge is kept in Postgres under a random id that the browser
holds in a short-lived cookie, so any web process can finish what another began.
"""

import json
import secrets
import uuid
from collections.abc import Sequence
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import Any

import webauthn
from psycopg.types.json import Jsonb
from webauthn.helpers import parse_authentication_credential_json
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from duckbuild.db import Conn
from duckbuild.settings import Settings

CEREMONY_COOKIE = "duckbuild_ceremony"
CEREMONY_LIFETIME = timedelta(minutes=5)
LABEL_MAX = 64
DEFAULT_LABEL = "Passkey"


class PasskeyError(Exception):
    """A ceremony that can't be completed; the message is safe to show."""


def _save(conn: Conn, challenge: bytes, purpose: str, context: dict[str, Any]) -> str:
    ceremony_id = secrets.token_bytes(32)
    conn.execute("delete from webauthn_challenges where expires_at < now()")
    conn.execute(
        "insert into webauthn_challenges (id, challenge, purpose, context, expires_at)"
        " values (%s, %s, %s, %s, now() + %s)",
        (ceremony_id, challenge, purpose, Jsonb(context), CEREMONY_LIFETIME),
    )
    return ceremony_id.hex()


def take(conn: Conn, ceremony_id: str | None, purposes: tuple[str, ...]) -> dict[str, Any]:
    """Remove and return a live ceremony, so each challenge is used once."""
    try:
        key = bytes.fromhex(ceremony_id or "")
    except ValueError:
        key = b""
    row = conn.execute(
        "delete from webauthn_challenges where id = %s and expires_at > now() returning *", (key,)
    ).fetchone()
    if row is None or row["purpose"] not in purposes:
        raise PasskeyError("This sign-in attempt has expired. Please try again.")
    return row


def begin_registration(
    conn: Conn,
    settings: Settings,
    *,
    instance_name: str,
    purpose: str,
    context: dict[str, Any],
    webauthn_id: bytes,
    email: str,
    display_name: str,
    exclude: Sequence[bytes] = (),
) -> tuple[str, str]:
    """Start registering a passkey. Returns the ceremony id and the options JSON for the browser."""
    options = webauthn.generate_registration_options(
        rp_id=settings.rp_id,
        rp_name=instance_name,
        user_id=webauthn_id,
        user_name=email,
        user_display_name=display_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=c) for c in exclude],
    )
    context = {**context, "webauthn_id": webauthn_id.hex()}
    return _save(conn, options.challenge, purpose, context), webauthn.options_to_json(options)


def finish_registration(settings: Settings, ceremony: dict[str, Any], credential: str):
    try:
        return webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=bytes(ceremony["challenge"]),
            expected_rp_id=settings.rp_id,
            expected_origin=settings.origin,
            require_user_verification=True,
        )
    except Exception as e:
        raise PasskeyError("That passkey couldn't be verified.") from e


@cache
def _providers() -> dict[str, dict[str, str]]:
    # Refreshed by bin/update-passkey-providers.
    return json.loads((Path(__file__).parent / "passkey_providers.json").read_text())


def provider(aaguid: uuid.UUID | str | None) -> dict[str, str] | None:
    """The name, and for well-known ones light and dark icons, of what made a passkey. None when unknown,
    including the all-zero AAGUID some authenticators report to stay anonymous."""
    return _providers().get(str(aaguid).lower()) if aaguid else None


def clean_label(label: str) -> str:
    return " ".join(label.split())[:LABEL_MAX]


def save_passkey(conn: Conn, settings: Settings, user_id: int, verified, transports: list[str]) -> None:
    # Named for its provider to begin with, so two passkeys can be told apart before anyone renames them.
    aaguid = uuid.UUID(verified.aaguid) if verified.aaguid else None
    known = provider(aaguid)
    conn.execute(
        "insert into passkeys (user_id, credential_id, public_key, sign_count, transports, aaguid, label, rp_id)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            user_id,
            verified.credential_id,
            verified.credential_public_key,
            verified.sign_count,
            transports,
            aaguid,
            clean_label(known["name"]) if known else DEFAULT_LABEL,
            settings.rp_id,
        ),
    )


def begin_login(conn: Conn, settings: Settings) -> tuple[str, str]:
    # No allow list: the browser offers whichever passkeys it holds for this site.
    options = webauthn.generate_authentication_options(
        rp_id=settings.rp_id, user_verification=UserVerificationRequirement.REQUIRED
    )
    return _save(conn, options.challenge, "login", {}), webauthn.options_to_json(options)


def finish_login(conn: Conn, settings: Settings, ceremony: dict[str, Any], credential: str) -> int:
    """Verify a sign-in and return the user's id."""
    try:
        parsed = parse_authentication_credential_json(credential)
    except Exception as e:
        raise PasskeyError("That passkey response was malformed.") from e
    key = conn.execute(
        "select p.id, p.user_id, p.public_key, p.sign_count from passkeys p"
        " join users u on u.id = p.user_id"
        " where p.credential_id = %s and p.rp_id = %s and u.disabled_at is null",
        (parsed.raw_id, settings.rp_id),
    ).fetchone()
    if key is None:
        raise PasskeyError("That passkey isn't registered here.")
    try:
        verified = webauthn.verify_authentication_response(
            credential=parsed,
            expected_challenge=bytes(ceremony["challenge"]),
            expected_rp_id=settings.rp_id,
            expected_origin=settings.origin,
            credential_public_key=bytes(key["public_key"]),
            credential_current_sign_count=key["sign_count"],
            require_user_verification=True,
        )
    except Exception as e:
        raise PasskeyError("That passkey couldn't be verified.") from e
    conn.execute(
        "update passkeys set sign_count = %s, last_used_at = now() where id = %s",
        (verified.new_sign_count, key["id"]),
    )
    return key["user_id"]
