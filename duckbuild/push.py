"""Push notifications: alerts on a person's devices, through each browser's own push service (Web Push).

A person turns them on per device on their Account page; the browser gives a subscription (an endpoint at its push
service, and keys to encrypt for it), which is kept here. An alert goes to the devices of everyone whose email
address it's sent to, so a device gets what that person's inbox gets. Each push is encrypted for its device
(RFC 8291) and signed with the instance's VAPID key (RFC 8292), so the push service can neither read it nor take it
from anyone else. Only the worker sends: the signing key is sealed like every other secret.

Nothing here needs an outside account. A phone needs the app added to its Home Screen first, which is how iOS
allows web push.
"""

import base64
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import http_ece
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from duckbuild import alerts, sealing
from duckbuild.db import Conn
from duckbuild.settings import Settings

log = logging.getLogger(__name__)

# How long a push service keeps trying to reach a device that's off; alerts older than this aren't news.
TTL_SECONDS = 24 * 60 * 60
MAX_LABEL = 80


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# The instance's key pair


def public_key(conn: Conn, settings: Settings) -> str | None:
    """The VAPID public key browsers subscribe with, made the first time it's asked for.

    The web app can seal but not open secrets, so it makes the pair, keeps the public half as it is and seals the
    private half, which only the worker opens to sign pushes.
    """
    row = conn.execute("select vapid_public_key from instance for update").fetchone()
    assert row is not None
    if row["vapid_public_key"]:
        return row["vapid_public_key"]
    if not settings.secrets_public_key:
        return None  # Without the key to seal it with, there's nowhere safe to keep the signing key.
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    public = b64url(
        key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )
    secret = conn.execute(
        "insert into secrets (purpose, sealed, hint) values ('vapid', %s, '') returning id",
        (sealing.seal(settings.secrets_public_key, pem),),
    ).fetchone()
    assert secret is not None
    conn.execute("update instance set vapid_public_key = %s, vapid_secret_id = %s", (public, secret["id"]))
    return public


# Subscriptions


class Invalid(Exception):
    pass


def subscribe(conn: Conn, user_id: int, data: dict[str, Any], user_agent: str) -> int:
    """Keep a browser's subscription for this person. The same endpoint again replaces the old one."""
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    if not isinstance(endpoint, str) or urlsplit(endpoint).scheme != "https" or len(endpoint) > 2000:
        raise Invalid("The browser gave a push address that isn't HTTPS.")
    try:
        p256dh, auth = unb64url(str(keys.get("p256dh", ""))), unb64url(str(keys.get("auth", "")))
    except ValueError:
        raise Invalid("The browser's push keys aren't readable.") from None
    if len(p256dh) != 65 or p256dh[0] != 4 or len(auth) != 16:
        raise Invalid("The browser's push keys aren't the kind Web Push uses.")
    row = conn.execute(
        "insert into push_subscriptions (user_id, endpoint, p256dh, auth, label) values (%s, %s, %s, %s, %s)"
        " on conflict (endpoint) do update set user_id = excluded.user_id, p256dh = excluded.p256dh,"
        " auth = excluded.auth, label = excluded.label, last_error = null returning id",
        (user_id, endpoint, b64url(p256dh), b64url(auth), device_label(user_agent)),
    ).fetchone()
    assert row is not None
    return row["id"]


def device_label(user_agent: str) -> str:
    """A short name for a device from its browser's user agent, e.g. Safari on iPhone."""
    ua = user_agent or ""
    device = next(
        (
            name
            for token, name in (
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Android", "Android"),
                ("Macintosh", "Mac"),
                ("Windows", "Windows"),
                ("CrOS", "ChromeOS"),
                ("Linux", "Linux"),
            )
            if token in ua
        ),
        None,
    )
    browser = next(
        (
            name
            for token, name in (
                ("Edg/", "Edge"),
                ("Firefox/", "Firefox"),
                ("FxiOS", "Firefox"),
                ("CriOS", "Chrome"),
                ("Chrome/", "Chrome"),
                ("Safari/", "Safari"),
            )
            if token in ua
        ),
        None,
    )
    if device in ("iPhone", "iPad") and "Safari/" not in ua:
        browser = "Home Screen app"
    label = " on ".join(p for p in (browser, device) if p) or "This browser"
    return label[:MAX_LABEL]


def devices(conn: Conn, user_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select id, label, endpoint, created_at, last_sent_at, last_error from push_subscriptions"
        " where user_id = %s order by created_at",
        (user_id,),
    ).fetchall()


# Queueing


def queue(conn: Conn, alert_id: int, emails: list[str]) -> int:
    """A push to every device of everyone the alert is emailed to. Returns how many."""
    rows = conn.execute(
        "insert into push_deliveries (alert_id, subscription_id)"
        " select %s, s.id from push_subscriptions s join users u on u.id = s.user_id"
        " where lower(u.email) = any(%s) and u.disabled_at is null returning id",
        (alert_id, [e.lower() for e in emails]),
    ).fetchall()
    return len(rows)


def queue_test(conn: Conn, user_id: int, subscription_id: int, base_url: str, instance_name: str) -> int:
    alert = conn.execute(
        "insert into alerts (kind, subject, body, push_title, push_body, link)"
        " values ('test', %s, '', %s, %s, %s) returning id",
        (
            f"[{instance_name}] Test notification",
            "Notifications are working",
            f"Failure and recovery alerts from {instance_name} arrive like this.",
            f"{base_url}/account/notifications",
        ),
    ).fetchone()
    assert alert is not None
    conn.execute(
        "insert into push_deliveries (alert_id, subscription_id) select %s, id from push_subscriptions"
        " where id = %s and user_id = %s",
        (alert["id"], subscription_id, user_id),
    )
    return alert["id"]


# Sending


@dataclass
class Result:
    outcome: str  # sent, gone (forget the device), dropped, retry
    detail: str | None = None


Sender = Callable[..., Result]


def vapid_header(private_key: ec.EllipticCurvePrivateKey, public: str, endpoint: str, subject: str) -> str:
    parts = urlsplit(endpoint)
    token = jwt.encode(
        {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": subject},
        private_key,
        algorithm="ES256",
    )
    return f"vapid t={token}, k={public}"


def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    """The payload encrypted for one browser (aes128gcm), with a key pair made for this message only."""
    return http_ece.encrypt(
        payload,
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=unb64url(p256dh),
        auth_secret=unb64url(auth),
        version="aes128gcm",
    )


def web_push_send(*, endpoint: str, body: bytes, authorization: str, topic: str) -> Result:
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "TTL": str(TTL_SECONDS),
            "Urgency": "high",
            "Topic": topic,
            "Authorization": authorization,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return Result("sent") if response.status < 300 else Result("retry", f"HTTP {response.status}")
    except urllib.error.HTTPError as e:
        text = e.read(300).decode(errors="replace").strip()
        detail = f"HTTP {e.code}" + (f": {text}" if text else "")
        if e.code in (404, 410):
            return Result("gone", detail)
        if e.code == 403:
            # The push service doesn't accept our key for this subscription, e.g. it was made with another one.
            return Result("gone", detail)
        if e.code in (408, 425, 429) or e.code >= 500:
            return Result("retry", detail)
        return Result("dropped", detail)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return Result("retry", str(getattr(e, "reason", e)))


def _signing_key(conn: Conn, settings: Settings) -> tuple[str | None, ec.EllipticCurvePrivateKey | None, str]:
    """(error, key, public key)."""
    row = conn.execute(
        "select i.vapid_public_key, s.sealed from instance i left join secrets s on s.id = i.vapid_secret_id"
    ).fetchone()
    assert row is not None
    if not row["sealed"] or not row["vapid_public_key"]:
        return "The instance has no push key yet.", None, ""
    if not settings.secrets_private_key:
        return "This process can't open secrets, so it can't sign pushes.", None, ""
    try:
        pem = sealing.open_sealed(settings.secrets_private_key, bytes(row["sealed"]))
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except Exception:
        return "The push key couldn't be opened. Was the key pair changed?", None, ""
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    return None, key, row["vapid_public_key"]


def deliver_pending(conn: Conn, settings: Settings, send: Sender = web_push_send, limit: int = 50) -> int:
    """Send the pushes that are due. Returns how many were attempted."""
    now = datetime.now(UTC)
    claimed = conn.execute(
        "update push_deliveries d set next_attempt_at = %s, attempts = attempts + 1"
        " where d.id in (select id from push_deliveries where status = 'pending' and next_attempt_at <= %s"
        "                order by next_attempt_at limit %s for update skip locked)"
        " returning d.id, d.attempts, d.alert_id, d.subscription_id",
        (now + alerts.LEASE, now, limit),
    ).fetchall()
    if not claimed:
        return 0
    error, key, public = _signing_key(conn, settings)
    for d in claimed:
        row = conn.execute(
            "select a.kind, coalesce(a.push_title, a.subject) as title, a.push_body, a.link, a.created_at, s.endpoint, s.p256dh, s.auth"
            " from alerts a, push_subscriptions s where a.id = %s and s.id = %s",
            (d["alert_id"], d["subscription_id"]),
        ).fetchone()
        if row is None:
            continue
        if now - row["created_at"] > alerts.EXPIRE_AFTER:
            _settle(conn, d["id"], "failed", "Not sent within 24 hours; dropped as stale.")
            continue
        if error or key is None:
            _retry(conn, d, error or "No push key.")
            continue
        payload = json.dumps(
            {
                "title": row["title"],
                "body": row["push_body"] or "",
                "url": row["link"],
                "tag": f"alert-{d['alert_id']}",
            }
        ).encode()
        result = send(
            endpoint=row["endpoint"],
            body=encrypt(payload, row["p256dh"], row["auth"]),
            authorization=vapid_header(key, public, row["endpoint"], settings.base_url),
            topic=f"alert-{d['alert_id']}",
        )
        if result.outcome == "sent":
            conn.execute(
                "update push_deliveries set status = 'sent', sent_at = now(), last_error = null where id = %s",
                (d["id"],),
            )
            conn.execute(
                "update push_subscriptions set last_sent_at = now(), last_error = null where id = %s",
                (d["subscription_id"],),
            )
        elif result.outcome == "gone":
            log.info("Forgetting push subscription %s: %s", d["subscription_id"], result.detail)
            conn.execute("delete from push_subscriptions where id = %s", (d["subscription_id"],))
        elif result.outcome == "dropped":
            _settle(conn, d["id"], "dropped", result.detail)
            conn.execute(
                "update push_subscriptions set last_error = %s where id = %s",
                (result.detail, d["subscription_id"]),
            )
        else:
            _retry(conn, d, result.detail or "Unknown error")
            conn.execute(
                "update push_subscriptions set last_error = %s where id = %s",
                (result.detail, d["subscription_id"]),
            )
    return len(claimed)


def _settle(conn: Conn, delivery_id: int, status: str, error: str | None) -> None:
    conn.execute(
        "update push_deliveries set status = %s, last_error = %s where id = %s", (status, error, delivery_id)
    )


def _retry(conn: Conn, delivery: dict[str, Any], error: str) -> None:
    wait = alerts.BACKOFF_MINUTES[min(delivery["attempts"], len(alerts.BACKOFF_MINUTES)) - 1]
    conn.execute(
        "update push_deliveries set last_error = %s, next_attempt_at = now() + make_interval(mins => %s)"
        " where id = %s",
        (error, wait, delivery["id"]),
    )
