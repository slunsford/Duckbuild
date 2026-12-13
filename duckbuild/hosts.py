"""Moving the instance to a new host name.

The host name comes from DOMAIN in .env, so it changes when someone edits that and restarts. The web app notes the host
it starts under, and when it differs from the last one it records the move and sees to what follows from it:

- A passkey works only on the host it was made for, so everyone who had one gets a link to add one for the new host,
  emailed when Resend is set up. An admin can also make one on the People page, and `duckbuild use-passkeys` prints
  one for each admin.
- The worker points the GitHub App's webhook at the new host, if it pointed at one the instance moved from.
- Under single sign-on, the provider needs the new redirect URI, which only an admin can add there.
- Caddy keeps answering at the old host while its DNS still points here, redirecting to the new one (see the
  Caddyfile and `old_host` below).

Settings shows what's left until it's all done or an admin dismisses it.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from duckbuild import alerts, audit, auth, invites, mail, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

# A link sent for a move lasts as long as an invite: people may not look for a few days.
LINK_LIFETIME = timedelta(days=7)


def note_start(conn: Conn, settings: Settings) -> int | None:
    """Called as the web app starts. Returns the id of the move it recorded, if the host has changed."""
    host = settings.rp_id
    conn.execute("update passkeys set rp_id = %s where rp_id is null", (host,))
    instance = conn.execute("select * from instance for update").fetchone()
    assert instance is not None
    old = instance["host"]
    if old == host:
        return None
    conn.execute("update instance set host = %s", (host,))
    if old is None:
        return None
    links = instance["sign_in_method"] == "passkeys" and instance["setup_done_at"] is not None
    change = conn.execute(
        "insert into host_changes (old_host, new_host, passkey_links, github_status, oidc_pending)"
        " values (%s, %s, %s, %s, %s) returning id",
        (
            old,
            host,
            links,
            "pending" if instance["github_app_id"] else None,
            instance["sign_in_method"] == "oidc",
        ),
    ).fetchone()
    assert change is not None
    audit.record(conn, None, "instance.host", "instance", None, {"from": old, "to": host})
    log.warning("The host name changed from %s to %s.", old, host)
    if links:
        email = invites.can_email(instance, settings)
        for person in needing_passkeys(conn, host):
            issue_link(conn, settings, person["id"], email=email)
    return change["id"]


def needing_passkeys(conn: Conn, host: str) -> list[dict[str, Any]]:
    """Enabled people who had a passkey, but none for this host, with how their newest live link is being emailed."""
    return conn.execute(
        "select u.id, u.email, u.display_name, (select r.email_status::text from passkey_recoveries r"
        "   where r.user_id = u.id and r.used_at is null and r.expires_at > now()"
        "   order by r.created_at desc limit 1) as link_email"
        " from users u where u.disabled_at is null"
        " and exists (select 1 from passkeys p where p.user_id = u.id)"
        " and not exists (select 1 from passkeys p where p.user_id = u.id and p.rp_id = %s)"
        " order by u.display_name",
        (host,),
    ).fetchall()


def issue_link(
    conn: Conn, settings: Settings, user_id: int, *, email: bool, lifetime: timedelta = LINK_LIFETIME
) -> str:
    """A one-time link that adds a passkey to someone's account, emailed if asked. Their older unused links stop
    working. Returns the link, which is shown once: only the token's hash is kept."""
    token = auth.new_token()
    conn.execute("delete from passkey_recoveries where user_id = %s and used_at is null", (user_id,))
    sealed = (
        sealing.seal(settings.secrets_public_key, token) if email and settings.secrets_public_key else None
    )
    conn.execute(
        "insert into passkey_recoveries (token_hash, user_id, expires_at, sealed_token, email_status)"
        " values (%s, %s, now() + %s, %s, %s)",
        (auth.token_hash(token), user_id, lifetime, sealed, "pending" if sealed else None),
    )
    audit.record(conn, None, "passkey.recovery_link", "user", user_id, {"emailed": bool(sealed)})
    return f"{settings.base_url}/recover/{token}"


def latest(conn: Conn, settings: Settings) -> dict[str, Any] | None:
    """The move to this host, with what's left of it, while there's anything left and it isn't dismissed."""
    host = settings.rp_id
    change = conn.execute(
        "select * from host_changes where new_host = %s and dismissed_at is null order by id desc limit 1",
        (host,),
    ).fetchone()
    if change is None:
        return None
    waiting = needing_passkeys(conn, host) if change["passkey_links"] else []
    change["waiting"] = waiting
    change["emailed"] = any(p["link_email"] for p in waiting)
    change["redirect_uri"] = f"{settings.base_url}/auth/oidc/callback"
    if not waiting and change["github_status"] in (None, "done") and not change["oidc_pending"]:
        return None
    return change


def dismiss(conn: Conn, change_id: int, user_id: int) -> None:
    conn.execute("update host_changes set dismissed_at = now() where id = %s", (change_id,))
    audit.record(conn, user_id, "instance.host_dismiss", "instance", None)


def oidc_signed_in(conn: Conn, host: str) -> None:
    """Someone signed in through the provider here, so it has the new redirect URI."""
    conn.execute("update host_changes set oidc_pending = false where new_host = %s and oidc_pending", (host,))


def old_host(conn: Conn, host: str, current: str) -> bool:
    """Whether Caddy should answer at this host, to redirect it here: it's one the instance has moved from."""
    if host.lower() == current.lower():
        return False
    return (
        conn.execute("select 1 from host_changes where lower(old_host) = lower(%s)", (host,)).fetchone()
        is not None
    )


# The worker's part


def point_github_hook(conn: Conn, settings: Settings, app) -> None:
    """Point the GitHub App's webhook at this host, once after a move. `app` is the GitHubApp, or None when it isn't
    set up or its key can't be opened.

    Two instances can share an app, such as a deployed one and a development server, and its webhook goes to one of
    them. So it's only taken from a host this instance had, never from another's.
    """
    change = conn.execute(
        "select id from host_changes where github_status = 'pending' and new_host = %s order by id desc limit 1",
        (settings.rp_id,),
    ).fetchone()
    if change is None:
        return
    if app is None:
        status, error = "failed", "The GitHub App's key couldn't be opened."
    else:
        try:
            now_at = (urlsplit(app.hook_config().get("url") or "").hostname or "").lower()
            if now_at and now_at != settings.rp_id.lower() and not old_host(conn, now_at, settings.rp_id):
                status, error = "failed", f"it sends events to {now_at}, which isn't a host this instance had"
            else:
                app.set_hook_url(f"{settings.base_url}/webhooks/github")
                status, error = "done", None
        except Exception as e:
            status, error = "failed", str(e)
    conn.execute(
        "update host_changes set github_status = %s, github_error = %s where id = %s",
        (status, error, change["id"]),
    )


def message(
    instance: dict[str, Any], *, old_host: str, new_host: str, expires_at: datetime, link: str
) -> mail.Message:
    name = instance["name"]
    return mail.Message(
        kind="passkey",
        instance_name=name,
        accent=instance["accent_color"],
        subject=f"{name} has moved to {new_host}",
        headline=f"{name} has moved to {new_host}",
        intro=f"Passkeys made for {old_host} don't work at {new_host}. Add one for the new address to keep signing in.",
        link=link,
        link_label="Add Passkey",
        note=f"This link works once, until {expires_at.astimezone(UTC):%B %-d, %Y at %H:%M} UTC.",
    )


def deliver_pending(
    conn: Conn, settings: Settings, send: alerts.Sender = alerts.resend_send, limit: int = 50
) -> int:
    """Send the passkey links that are due. Returns how many were attempted."""
    now = datetime.now(UTC)
    claimed = conn.execute(
        "update passkey_recoveries r set email_next_attempt_at = %s, email_attempts = email_attempts + 1"
        " from users u where u.id = r.user_id and r.token_hash in (select token_hash from passkey_recoveries"
        "   where email_status = 'pending' and used_at is null and email_next_attempt_at <= %s"
        "   order by email_next_attempt_at limit %s for update skip locked)"
        " returning r.token_hash, u.email, r.sealed_token, r.created_at, r.expires_at, r.email_attempts",
        (now + alerts.LEASE, now, limit),
    ).fetchall()
    if not claimed:
        return 0

    instance = conn.execute("select name, accent_color from instance").fetchone()
    change = conn.execute("select old_host, new_host from host_changes order by id desc limit 1").fetchone()
    assert instance is not None
    config_error, api_key, sender = alerts.resend_config(conn, settings)
    for link in claimed:
        if now - link["created_at"] > alerts.EXPIRE_AFTER:
            _settle(conn, link, "failed", "Not sent within 24 hours.")
            continue
        if change is None or not alerts.valid_email(link["email"]):
            _settle(
                conn, link, "dropped", "Not a valid email address." if change else "No move to tell them of."
            )
            continue
        if config_error:
            _retry(conn, link, config_error)
            continue
        assert api_key and sender and settings.secrets_private_key
        try:
            token = sealing.open_sealed(settings.secrets_private_key, bytes(link["sealed_token"]))
        except Exception:
            _settle(conn, link, "failed", "The link couldn't be opened. Was the key pair changed?")
            continue
        email = message(
            instance,
            old_host=change["old_host"],
            new_host=change["new_host"],
            expires_at=link["expires_at"],
            link=f"{settings.base_url}/recover/{token}",
        )
        text, html = mail.render(email)
        result = send(
            api_key=api_key,
            sender=sender,
            to=link["email"],
            subject=email.subject,
            text=text,
            html=html,
            idempotency_key=f"duckbuild-passkey-{bytes(link['token_hash']).hex()}",
        )
        if result.outcome == "retry":
            _retry(conn, link, result.detail or "Unknown error")
        else:
            if result.outcome == "dropped":
                log.warning("Dropping passkey link email to %s: %s", link["email"], result.detail)
            _settle(conn, link, result.outcome, result.detail)
    return len(claimed)


def _settle(conn: Conn, link: dict[str, Any], status: str, error: str | None) -> None:
    conn.execute(
        "update passkey_recoveries set email_status = %s, email_error = %s, sealed_token = null where token_hash = %s",
        (status, error, link["token_hash"]),
    )


def _retry(conn: Conn, link: dict[str, Any], error: str) -> None:
    wait = alerts.BACKOFF_MINUTES[min(link["email_attempts"], len(alerts.BACKOFF_MINUTES)) - 1]
    conn.execute(
        "update passkey_recoveries set email_error = %s, email_next_attempt_at = now() + make_interval(mins => %s)"
        " where token_hash = %s",
        (error, wait, link["token_hash"]),
    )
