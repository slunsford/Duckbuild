"""Entra ID access tokens on the API and MCP server, for an app that signs people in with Entra and calls Duckbuild as
them, such as a BI app: at sign-in it asks Entra for Duckbuild's scopes too, and sends the access token it gets.

Only while the instance signs in with Entra ID. The token must be a v2 access token from the instance's issuer (its
tenant), for Duckbuild's own app registration (aud is its client ID), signed with a key Entra publishes for it, and
sent by an app an admin allowed on the Sign-in settings page (azp). It must carry delegated scopes (scp), named as
Duckbuild's, so an app-only token, with no person behind it, is refused. The scopes are capped by the person's role,
as a Duckbuild token's are.

The person is matched by their object ID (oid), which is the same in every app's tokens; their subject (sub) differs
from app to app, so it can't be. Browser sign-in keeps their object ID (oidc.signed_in). Someone whose address has an
account that hasn't kept one yet is told to sign in once in a browser, rather than given a second account. Someone
with no account gets one as browser sign-in would give it: from an invite, or as a viewer if the instance lets anyone
in.

A person's use of an app is an API token (tokens.py), made on the app's first call and listed under their Connected
Apps, so the rate limit, the audit log and the query log treat it as they do any token. Revoking it refuses that app's
tokens for them until they allow it again.
"""

import secrets
import threading
import time
from datetime import UTC, datetime
from typing import Any

import jwt

from duckbuild import audit, auth, oidc, tokens
from duckbuild.db import Conn

# Published keys are fetched again after this long, or sooner for a key ID not among them, at most this often, so a
# stream of made-up key IDs can't make every call fetch them.
KEYS_TTL = 3600.0
KEYS_REFETCH = 300.0
LEEWAY = 60
_keys: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_keys_lock = threading.Lock()


def looks_like_one(secret: str) -> bool:
    """Whether a bearer token is a JWT rather than one of Duckbuild's own."""
    return not secret.startswith(tokens.PREFIX) and secret.count(".") == 2


def accepted(instance: dict[str, Any]) -> bool:
    """Whether the instance takes Entra tokens: while it signs in with Entra ID."""
    return (
        instance.get("sign_in_method") == "oidc"
        and instance.get("oidc_provider") == "entra"
        and oidc.configured(instance)
    )


def _published(issuer: str, kid: str | None) -> list[dict[str, Any]]:
    """The keys Entra signs the issuer's tokens with, fetched again when they're old, or for a key ID they don't
    have (Entra rotates its keys) at most every KEYS_REFETCH seconds."""
    now = time.monotonic()
    with _keys_lock:
        cached = _keys.get(issuer)
    if cached:
        age = now - cached[0]
        known = any(k.get("kid") == kid for k in cached[1])
        if age < KEYS_TTL and (known or age < KEYS_REFETCH):
            return cached[1]
    doc = oidc.discover(issuer)
    keys = oidc.fetch(doc["jwks_uri"]).get("keys") or []
    with _keys_lock:
        _keys[issuer] = (now, keys)
    return keys


def forget_keys() -> None:
    with _keys_lock:
        _keys.clear()


def verify(instance: dict[str, Any], token: str) -> dict[str, Any]:
    """The token's claims, once it checks out. Raises TokenError saying what's wrong."""
    name = instance.get("name") or "Duckbuild"
    try:
        header = jwt.get_unverified_header(token)
        unverified = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        raise tokens.TokenError("That token isn't valid.") from None
    if unverified.get("ver") == "1.0":
        raise tokens.TokenError(
            f"That's a v1 Entra token. Set requestedAccessTokenVersion to 2 in {name}'s app registration manifest."
        )
    if header.get("alg") != "RS256":
        raise tokens.TokenError("That token isn't signed the way Entra signs access tokens.")
    issuer, client_id = instance["oidc_issuer"], instance["oidc_client_id"]
    try:
        keys = [k for k in _published(issuer, header.get("kid")) if k.get("kid") == header.get("kid")]
    except oidc.OIDCError as e:
        raise tokens.TokenError(f"Couldn't check the token with Entra: {e}") from None
    if not keys:
        raise tokens.TokenError("That token is signed with a key Entra doesn't publish for this tenant.")
    try:
        return jwt.decode(
            token,
            jwt.PyJWK(keys[0]).key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=issuer,
            leeway=LEEWAY,
            options={"require": ["exp", "iat", "iss", "aud", "oid"]},
        )
    except jwt.InvalidAudienceError:
        raise tokens.TokenError(
            f"That token is for another app. Ask Entra for {name}'s scopes, such as api://{client_id}/query."
        ) from None
    except jwt.ExpiredSignatureError:
        raise tokens.TokenError("That access token has expired.") from None
    except jwt.PyJWTError as e:
        raise tokens.TokenError(f"That token didn't check out: {e}.") from None


def authenticate(conn: Conn, token: str) -> tokens.Identity:
    """The person an Entra access token is for, acting through its app's API token. Raises TokenError."""
    instance = conn.execute(
        "select name, sign_in_method, oidc_provider, oidc_issuer, oidc_client_id, oidc_new_accounts from instance"
    ).fetchone()
    if instance is None or not accepted(instance):
        raise tokens.TokenError(
            "That isn't an API token. Make one on your account page: this instance takes Entra tokens only while"
            " people sign in with Entra ID."
        )
    claims = verify(instance, token)
    scopes = set(str(claims.get("scp") or "").split())
    if not scopes:
        raise tokens.TokenError("That token has no delegated scopes, so it doesn't act for anyone.")
    app_id = str(claims.get("azp") or "")
    app = conn.execute("select * from entra_apps where client_id = %s", (app_id,)).fetchone()
    if app is None:
        raise tokens.TokenError(
            f"The app {app_id or 'that sent this token'} can't call {instance['name']}. An admin allows it on"
            " Settings › Sign-in."
        )
    user = _person(conn, instance, claims)
    control = next((s for s in reversed(tokens.CONTROL_SCOPES) if s in scopes), None)
    query = "query" in scopes
    capped = tokens.cap(control, user["role"])
    if capped is None and not query:
        raise tokens.TokenError(
            f"The token's scopes ({', '.join(sorted(scopes))}) give nothing your role allows. It needs query, or"
            " read, operate or admin up to your role."
        )
    row = _token(conn, user["id"], app, control, query)
    return tokens.Identity(token_id=row["id"], label=app["name"], user=user, control=capped, query=query)


def _person(conn: Conn, instance: dict[str, Any], claims: dict[str, Any]) -> dict[str, Any]:
    """The account an Entra token is for, by object ID, or a new one where browser sign-in would make it."""
    issuer, oid = instance["oidc_issuer"], str(claims["oid"])
    columns = "id, email, display_name, kind, role::text as role, disabled_at"
    user = conn.execute(
        f"select {columns} from users where oidc_issuer = %s and oidc_object_id = %s", (issuer, oid)
    ).fetchone()
    if user is None:
        email = oidc._email(claims)
        if email is None:
            raise tokens.TokenError(
                "The token doesn't give an email address, so there's no account to match."
            )
        if conn.execute("select 1 from users where email = %s", (email,)).fetchone():
            raise tokens.TokenError(
                f"{email}'s account here isn't linked to Entra yet. Sign in to {instance['name']} once in a"
                " browser, then try again."
            )
        user = _join(conn, instance, claims, email, oid, columns)
    if user["disabled_at"] is not None:
        raise tokens.TokenError("Your account is disabled. Ask an admin to enable it.")
    return {k: user[k] for k in ("id", "email", "display_name", "kind", "role")}


def _join(
    conn: Conn, instance: dict[str, Any], claims: dict[str, Any], email: str, oid: str, columns: str
) -> dict[str, Any]:
    """A new account for someone Entra vouches for, as browser sign-in would make it (oidc.account_for)."""
    invite = conn.execute(
        "select role::text as role from invites where email = %s and accepted_at is null and expires_at > now()"
        " order by created_at desc limit 1 for update",
        (email,),
    ).fetchone()
    if invite is None and instance["oidc_new_accounts"] != "viewer":
        raise tokens.TokenError(f"{email} doesn't have an account here. Ask an admin for an invite.")
    role = invite["role"] if invite else "viewer"
    name = str(claims.get("name") or "").strip()[:200] or email
    # Two first calls at once make one account; the second finds the first's.
    user = conn.execute(
        "insert into users (email, display_name, role, webauthn_id, oidc_issuer, oidc_object_id)"
        f" values (%s, %s, %s, %s, %s, %s) on conflict do nothing returning {columns}",
        (email, name, role, secrets.token_bytes(32), instance["oidc_issuer"], oid),
    ).fetchone()
    if user is None:
        found = conn.execute(
            f"select {columns} from users where oidc_issuer = %s and oidc_object_id = %s",
            (instance["oidc_issuer"], oid),
        ).fetchone()
        if found is None:
            raise tokens.TokenError(
                f"{email}'s account here isn't linked to Entra yet. Sign in once in a browser."
            )
        return found
    if invite:
        conn.execute(
            "update invites set accepted_at = now() where email = %s and accepted_at is null", (email,)
        )
    audit.record(
        conn,
        user["id"],
        "user.invite" if invite else "user.oidc_join",
        "user",
        user["id"],
        {"role": role, "via": "entra_token"},
    )
    return user


def connected(conn: Conn, user_id: int) -> list[dict[str, Any]]:
    """The apps a person has used with their Entra sign-in, revoked ones too, so they can allow them again."""
    return conn.execute(
        "select t.* from api_tokens t where t.user_id = %s and t.entra_app_id is not null order by t.created_at desc",
        (user_id,),
    ).fetchall()


def allow(conn: Conn, user_id: int, token_id: int) -> bool:
    """Let a revoked app's Entra tokens act for the person again."""
    row = conn.execute(
        "update api_tokens set revoked_at = null where id = %s and user_id = %s and entra_app_id is not null"
        " and revoked_at is not null returning label",
        (token_id, user_id),
    ).fetchone()
    if row:
        audit.record(conn, user_id, "api_token.allow", "api_token", token_id, {"label": row["label"]})
    return row is not None


def _token(conn: Conn, user_id: int, app: dict[str, Any], control: str | None, query: bool) -> dict[str, Any]:
    """The person's API token for the app, made on its first call and kept to the latest token's scopes."""
    row = conn.execute(
        "insert into api_tokens (user_id, label, token_hash, hint, control_scope, query, entra_app_id)"
        " values (%s, %s, %s, '', %s, %s, %s)"
        " on conflict (user_id, entra_app_id) where entra_app_id is not null do nothing returning *",
        (user_id, app["name"], auth.token_hash(secrets.token_urlsafe(32)), control, query, app["id"]),
    ).fetchone()
    if row is not None:
        audit.record(
            conn,
            user_id,
            "api_token.create",
            "api_token",
            row["id"],
            {"label": app["name"], "control_scope": control, "query": query, "via": "entra"},
        )
    else:
        row = conn.execute(
            "select * from api_tokens where user_id = %s and entra_app_id = %s", (user_id, app["id"])
        ).fetchone()
        assert row is not None
    if row["revoked_at"] is not None:
        raise tokens.TokenError(
            f"You revoked {app['name']} on your account page. Allow it again there to use it."
        )
    now = datetime.now(UTC)
    stale = row["last_used_at"] is None or now - row["last_used_at"] > tokens.TOUCH_EVERY
    if stale or (row["control_scope"], row["query"], row["label"]) != (control, query, app["name"]):
        conn.execute(
            "update api_tokens set last_used_at = now(), control_scope = %s, query = %s, label = %s where id = %s",
            (control, query, app["name"], row["id"]),
        )
    return row
