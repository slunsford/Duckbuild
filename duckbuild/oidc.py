"""Single sign-on through an OIDC identity provider.

The authorization code flow with PKCE. The web app proves itself to the provider with a certificate of its own
(private_key_jwt), so there is no client secret for it to hold: secrets stay readable only by the worker. An admin
uploads the certificate to the provider, or points the provider at the instance's JWKS.

The instance trusts exactly one issuer; in Entra ID that is one tenant's issuer URL, so only that tenant's people
get in. For a provider it knows by name, the issuer is built from a tenant ID or domain rather than typed. Someone
is matched by the issuer and subject the provider gives them; the first time, by email, to an invite or to an
account they had before single sign-on.
"""

import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from jwt.algorithms import RSAAlgorithm
from nacl.exceptions import CryptoError

from duckbuild import audit, branding, sealing, updates
from duckbuild.db import Conn

log = logging.getLogger(__name__)

LOGIN_LIFETIME = timedelta(minutes=10)
# Under single sign-on, how long after someone last signs in at the provider their passkey still works: long
# enough to ride out an outage, short enough that removing them at the provider soon locks them out here too.
PASSKEY_WINDOW = timedelta(days=30)
CERTIFICATE_LIFETIME = timedelta(days=730)
DISCOVERY_TTL = 3600
SCOPES = "openid email profile"
# Entra ID's ID token has no picture, so its sign-in also asks to read the person's own profile in Microsoft Graph,
# once, for their photo. The access token for it is used right away and never kept.
GRAPH_PHOTO = "https://graph.microsoft.com/v1.0/me/photo/$value"
PHOTO_TIMEOUT = 5
# Asymmetric algorithms only: an ID token signed with a shared secret could be forged by anyone holding it.
ID_TOKEN_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class OIDCError(Exception):
    """Something a person can read: why a sign-in or a setup check didn't work."""


# HTTP, kept to one function so tests can stand a fake provider in its place.


def fetch(url: str, form: dict[str, str] | None = None) -> dict[str, Any]:
    """GET a JSON document, or POST a form and read JSON back."""
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        detail = body.get("error_description") or body.get("error") or f"HTTP {e.code}"
        raise OIDCError(f"The provider said: {detail}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OIDCError(f"Couldn't reach the provider at {urllib.parse.urlsplit(url).netloc}: {e}") from None


_discovered: dict[str, tuple[float, dict[str, Any]]] = {}


def discover(issuer: str, *, fresh: bool = False) -> dict[str, Any]:
    """The issuer's OpenID configuration, cached for an hour."""
    cached = _discovered.get(issuer)
    if cached and not fresh and time.monotonic() - cached[0] < DISCOVERY_TTL:
        return cached[1]
    doc = fetch(issuer.rstrip("/") + "/.well-known/openid-configuration")
    if doc.get("issuer") != issuer:
        raise OIDCError(
            f"The provider calls itself {doc.get('issuer') or 'nothing'}, not {issuer}. Use its issuer URL exactly."
        )
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not doc.get(field):
            raise OIDCError(f"The provider's configuration has no {field}.")
    _discovered[issuer] = (time.monotonic(), doc)
    return doc


def clean_issuer(value: str) -> str:
    """An issuer URL as typed, checked for shape. Raises OIDCError."""
    value = value.strip()
    parts = urllib.parse.urlsplit(value)
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment:
        raise OIDCError("The issuer is an https:// URL, like https://sso.example.com/realms/acme.")
    if parts.path.rstrip("/").endswith(("/common/v2.0", "/organizations/v2.0", "/consumers/v2.0")):
        raise OIDCError(
            "Use your tenant's own issuer URL, with its tenant ID, so only your organization can sign in."
        )
    return value


# The providers the settings know by name. Each turns a field or two (a tenant ID, a domain) into the issuer URL,
# and back again for the form. Anything else is "other", given as the issuer URL itself.

PROVIDERS = {
    "entra": "Microsoft Entra ID",
    "okta": "Okta",
    "auth0": "Auth0",
    "keycloak": "Keycloak",
    "other": "Another OpenID Connect Provider",
}
# What the sign-in button says "Sign in with" when no button name is set. Entra ID's is always Microsoft's.
DEFAULT_NAMES = {"entra": "Microsoft", "okta": "Okta"}
_TENANT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def _host(value: str, example: str) -> str:
    """A domain as typed, or pulled out of a pasted URL."""
    value = value.strip().lower()
    host = urllib.parse.urlsplit(value if "//" in value else "https://" + value).hostname or ""
    if not _HOST.fullmatch(host):
        raise OIDCError(f"Enter the domain, like {example}.")
    return host


def issuer_for(provider: str, fields: dict[str, str]) -> str:
    """The issuer URL for a known provider's fields. Raises OIDCError."""
    if provider == "entra":
        # A pasted sign-in URL carries the tenant ID too; Entra ID's issuer for it is the v2.0 one.
        found = _TENANT_ID.search(fields.get("tenant", ""))
        if not found:
            raise OIDCError(
                "Enter the tenant ID, a GUID like 00000000-0000-0000-0000-000000000000. It's on the Overview page "
                "of Microsoft Entra ID, as Tenant ID."
            )
        return f"https://login.microsoftonline.com/{found.group(0).lower()}/v2.0"
    if provider == "okta":
        return "https://" + _host(fields.get("domain", ""), "acme.okta.com")
    if provider == "auth0":
        return "https://" + _host(fields.get("domain", ""), "acme.us.auth0.com") + "/"
    if provider == "keycloak":
        server = fields.get("server", "").strip().rstrip("/")
        realm = fields.get("realm", "").strip().strip("/")
        if not server:
            raise OIDCError("Enter the Keycloak server's URL, like https://sso.example.com.")
        if not realm or "/" in realm:
            raise OIDCError("Enter the realm's name.")
        return clean_issuer(f"{server}/realms/{urllib.parse.quote(realm)}")
    if provider == "other":
        return clean_issuer(fields.get("issuer", ""))
    raise OIDCError("Choose the identity provider.")


def fields_for(provider: str, issuer: str | None) -> dict[str, str]:
    """A saved issuer, split back into its provider's fields for the form."""
    issuer = issuer or ""
    parts = urllib.parse.urlsplit(issuer)
    if provider == "entra":
        found = _TENANT_ID.search(parts.path)
        return {"tenant": found.group(0) if found else ""}
    if provider in ("okta", "auth0"):
        return {"domain": parts.hostname or ""}
    if provider == "keycloak" and "/realms/" in issuer:
        server, realm = issuer.rsplit("/realms/", 1)
        return {"server": server, "realm": urllib.parse.unquote(realm)}
    return {"issuer": issuer}


def configured(instance: dict[str, Any]) -> bool:
    return bool(instance.get("oidc_issuer") and instance.get("oidc_client_id"))


def provider_name(instance: dict[str, Any]) -> str:
    """What the sign-in button calls the provider: "Sign in with Microsoft"."""
    provider = instance.get("oidc_provider") or "other"
    if provider == "entra":
        return DEFAULT_NAMES["entra"]
    return instance.get("oidc_display_name") or DEFAULT_NAMES.get(provider) or "single sign-on"


# The web app's key pairs and certificates.


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def check_sign_in_key(sign_in_key: str | None) -> str:
    """The key that encrypts the web app's private keys. Raises OIDCError when it's missing or malformed."""
    if not sign_in_key:
        raise OIDCError(
            "Set DUCKBUILD_SIGN_IN_KEY in .env first. duckbuild keygen sign-in prints one, and"
            " docker compose up -d applies it."
        )
    try:
        sealing.encrypt(sign_in_key, "")
    except ValueError, TypeError, CryptoError:
        raise OIDCError(
            "DUCKBUILD_SIGN_IN_KEY isn't a valid key. duckbuild keygen sign-in prints one."
        ) from None
    return sign_in_key


def private_key(key: dict[str, Any], sign_in_key: str | None) -> str:
    """A key's private half, decrypted. Raises OIDCError."""
    if key["private_key_pem"] is not None:
        return key["private_key_pem"]
    try:
        return sealing.decrypt(check_sign_in_key(sign_in_key), bytes(key["private_key_sealed"]))
    except CryptoError:
        raise OIDCError(
            "DUCKBUILD_SIGN_IN_KEY isn't the one the certificate's key was encrypted with. Put the old one back, or"
            " have an admin make a new certificate."
        ) from None


def usable(key: dict[str, Any] | None, sign_in_key: str | None) -> bool:
    try:
        return key is not None and bool(private_key(key, sign_in_key))
    except OIDCError:
        return False


def encrypt_keys(conn: Conn, sign_in_key: str | None) -> None:
    """Encrypt keys stored before there was a DUCKBUILD_SIGN_IN_KEY."""
    if not sign_in_key:
        return
    try:
        check_sign_in_key(sign_in_key)
    except OIDCError as e:
        log.error("%s", e)
        return
    for row in conn.execute(
        "select id, private_key_pem from oidc_keys where private_key_pem is not null for update"
    ).fetchall():
        conn.execute(
            "update oidc_keys set private_key_sealed = %s, private_key_pem = null where id = %s",
            (sealing.encrypt(sign_in_key, row["private_key_pem"]), row["id"]),
        )


def make_key(conn: Conn, host: str, sign_in_key: str | None) -> int:
    """A new key pair with a self-signed certificate, waiting for a test sign-in before it's used."""
    sign_in_key = check_sign_in_key(sign_in_key)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{host} sign-in")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + CERTIFICATE_LIFETIME)
        .sign(key, hashes.SHA256())
    )
    row = conn.execute(
        "insert into oidc_keys (private_key_sealed, certificate_pem, expires_at) values (%s, %s, %s) returning id",
        (
            sealing.encrypt(
                sign_in_key,
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
            ),
            certificate.public_bytes(serialization.Encoding.PEM).decode(),
            now + CERTIFICATE_LIFETIME,
        ),
    ).fetchone()
    assert row is not None
    return row["id"]


def _certificate(pem: str) -> x509.Certificate:
    return x509.load_pem_x509_certificate(pem.encode())


def thumbprint(certificate_pem: str) -> str:
    """The certificate's SHA-1 thumbprint as Entra ID shows it: upper-case hex."""
    return _certificate(certificate_pem).fingerprint(hashes.SHA1()).hex().upper()


def key_id(certificate_pem: str) -> str:
    """The x5t header Entra ID matches on, used as the kid for providers that read the JWKS."""
    return _b64url(_certificate(certificate_pem).fingerprint(hashes.SHA1()))


def keys(conn: Conn) -> list[dict[str, Any]]:
    """Every key, newest first, without the private halves."""
    rows = conn.execute(
        "select id, certificate_pem, expires_at, created_at, verified_at,"
        " private_key_pem is not null as unencrypted from oidc_keys order by id desc"
    ).fetchall()
    return [{**r, "thumbprint": thumbprint(r["certificate_pem"])} for r in rows]


def signing_key(conn: Conn) -> dict[str, Any] | None:
    return conn.execute(
        "select * from oidc_keys where verified_at is not null order by id desc limit 1"
    ).fetchone()


def newest_key(conn: Conn) -> dict[str, Any] | None:
    return conn.execute("select * from oidc_keys order by id desc limit 1").fetchone()


def jwks(conn: Conn) -> dict[str, Any]:
    """The public keys, for providers that fetch them rather than taking an uploaded certificate."""
    out = []
    for row in conn.execute("select certificate_pem from oidc_keys order by id desc"):
        certificate = _certificate(row["certificate_pem"])
        public = certificate.public_key()
        assert isinstance(public, rsa.RSAPublicKey)
        jwk = RSAAlgorithm.to_jwk(public, as_dict=True)
        kid = key_id(row["certificate_pem"])
        jwk.update(
            kid=kid,
            x5t=kid,
            use="sig",
            alg="RS256",
            x5c=[base64.b64encode(certificate.public_bytes(serialization.Encoding.DER)).decode()],
        )
        out.append(jwk)
    return {"keys": out}


def client_assertion(
    key: dict[str, Any], client_id: str, token_endpoint: str, sign_in_key: str | None
) -> str:
    now = int(time.time())
    kid = key_id(key["certificate_pem"])
    return jwt.encode(
        {
            "iss": client_id,
            "sub": client_id,
            "aud": token_endpoint,
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        },
        private_key(key, sign_in_key),
        algorithm="RS256",
        headers={"kid": kid, "x5t": kid},
    )


# The sign-in itself.


def begin(
    conn: Conn,
    instance: dict[str, Any],
    redirect_uri: str,
    *,
    purpose: str = "login",
    next_path: str = "/",
    user_id: int | None = None,
    key_id_: int | None = None,
) -> str:
    """Start a sign-in at the provider: the URL to send the browser to."""
    if not configured(instance):
        raise OIDCError("Single sign-on isn't set up yet.")
    doc = discover(instance["oidc_issuer"])
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    conn.execute("delete from oidc_logins where expires_at < now()")
    conn.execute(
        "insert into oidc_logins (state_hash, nonce, verifier, purpose, user_id, key_id, next, expires_at)"
        " values (%s, %s, %s, %s, %s, %s, %s, now() + %s)",
        (_hash(state), nonce, verifier, purpose, user_id, key_id_, next_path, LOGIN_LIFETIME),
    )
    params = {
        "response_type": "code",
        "client_id": instance["oidc_client_id"],
        "redirect_uri": redirect_uri,
        "scope": SCOPES + (" User.Read" if instance.get("oidc_provider") == "entra" else ""),
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
    }
    endpoint = doc["authorization_endpoint"]
    return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(params)


def _hash(state: str) -> bytes:
    return hashlib.sha256(state.encode()).digest()


def take(conn: Conn, state: str | None) -> dict[str, Any]:
    """The sign-in a callback belongs to, used up. Raises OIDCError when it's unknown or too old."""
    row = (
        conn.execute(
            "delete from oidc_logins where state_hash = %s and expires_at > now() returning *",
            (_hash(state),),
        ).fetchone()
        if state
        else None
    )
    if row is None:
        raise OIDCError("That sign-in has expired or was already used. Start again.")
    return row


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    email: str
    name: str
    # Their photo at the provider, as it came, or None when there's none or it couldn't be fetched.
    photo: bytes | None = None
    # Entra ID's object ID (oid), the same in every app's tokens, so an Entra access token can be matched to them
    # (entra.py). None from other providers.
    object_id: str | None = None


def finish(
    conn: Conn,
    instance: dict[str, Any],
    login: dict[str, Any],
    code: str,
    redirect_uri: str,
    sign_in_key: str | None,
) -> Identity:
    """Redeem the code the provider sent back, check the ID token, and say who signed in."""
    issuer, client_id = instance["oidc_issuer"], instance["oidc_client_id"]
    doc = discover(issuer)
    key = (
        conn.execute("select * from oidc_keys where id = %s", (login["key_id"],)).fetchone()
        if login["key_id"]
        else signing_key(conn)
    )
    if key is None:
        raise OIDCError("There's no certificate to sign in with. An admin needs to test sign-in first.")
    methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    if "private_key_jwt" not in methods:
        raise OIDCError(
            "This provider doesn't accept a certificate in place of a client secret (private_key_jwt),"
            " so it can't be used to sign in here."
        )
    tokens = fetch(
        doc["token_endpoint"],
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": login["verifier"],
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": client_assertion(key, client_id, doc["token_endpoint"], sign_in_key),
        },
    )
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str):
        raise OIDCError("The provider didn't send an ID token.")
    claims = _verify(doc, id_token, issuer, client_id)
    if claims.get("nonce") != login["nonce"]:
        raise OIDCError("The ID token is for a different sign-in. Start again.")
    email = _email(claims)
    if email is None:
        raise OIDCError(
            "The provider didn't say your email address. Add the email claim to the app's ID token."
        )
    name = str(claims.get("name") or "").strip() or email
    photo = _photo(instance, tokens, claims)
    oid = claims.get("oid") if instance.get("oidc_provider") == "entra" else None
    return Identity(
        issuer, str(claims["sub"]), email, name[:200], photo, oid if isinstance(oid, str) else None
    )


# The person's photo at the provider. A photo is a nicety: anything that goes wrong fetching it leaves it out
# rather than failing the sign-in.


def _photo(instance: dict[str, Any], tokens: dict[str, Any], claims: dict[str, Any]) -> bytes | None:
    try:
        if instance.get("oidc_provider") == "entra":
            access_token = tokens.get("access_token")
            if not isinstance(access_token, str):
                return None
            return fetch_image(GRAPH_PHOTO, {"Authorization": f"Bearer {access_token}"})
        picture = claims.get("picture")
        return fetch_image(picture) if isinstance(picture, str) else None
    except OIDCError:
        return None


def _public_https(url: str) -> None:
    """Refuse a URL that isn't https on a public address. A picture URL can come from what someone typed into
    their profile at the provider, so it mustn't reach anything on the server's own network."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise OIDCError("A photo has to come from an https:// URL.")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443)}
    except OSError:
        raise OIDCError(f"Couldn't find {parts.hostname}.") from None
    if not addresses or not all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses):
        raise OIDCError("A photo can't come from a private address.")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _public_https(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.remove_header("Authorization")  # Graph's token is for Graph only.
        return new


def fetch_image(url: str, headers: dict[str, str] | None = None) -> bytes | None:
    """An image's bytes, or None when there's none there (404). Raises OIDCError for anything else."""
    _public_https(url)
    opener = urllib.request.build_opener(_CheckedRedirects)
    request = urllib.request.Request(url, headers={"Accept": "image/*", **(headers or {})})
    try:
        with opener.open(request, timeout=PHOTO_TIMEOUT) as response:
            data = response.read(branding.MAX_UPLOAD_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise OIDCError(f"The photo request failed: HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OIDCError(f"Couldn't fetch the photo: {e}") from None
    if len(data) > branding.MAX_UPLOAD_BYTES:
        raise OIDCError("The photo is too large.")
    return data


def save_photo(conn: Conn, user_id: int, photo: bytes | None) -> None:
    """Use the provider's photo, unless the person uploaded one of their own."""
    if not photo:
        return
    checked = branding.check_photo(photo)
    if not checked.ok:
        return
    rendition = checked.renditions[0]
    saved = conn.execute(
        "insert into user_photos (user_id, content_type, data, source) values (%s, %s, %s, 'provider')"
        " on conflict (user_id) do update set content_type = excluded.content_type, data = excluded.data,"
        " updated_at = now() where user_photos.source = 'provider' and user_photos.data <> excluded.data"
        " returning user_id",
        (user_id, rendition.content_type, rendition.data),
    ).fetchone()
    if saved is not None:
        version = hashlib.sha256(rendition.data).hexdigest()[:10]
        conn.execute("update users set photo_version = %s where id = %s", (version, user_id))


def _verify(doc: dict[str, Any], id_token: str, issuer: str, client_id: str) -> dict[str, Any]:
    allowed = [
        a for a in doc.get("id_token_signing_alg_values_supported") or ["RS256"] if a in ID_TOKEN_ALGORITHMS
    ]
    try:
        header = jwt.get_unverified_header(id_token)
        published = fetch(doc["jwks_uri"]).get("keys") or []
        candidates = [k for k in published if not header.get("kid") or k.get("kid") == header.get("kid")]
        if not candidates:
            raise OIDCError("The ID token is signed with a key the provider doesn't publish.")
        return jwt.decode(
            id_token,
            jwt.PyJWK(candidates[0]).key,
            algorithms=allowed,
            audience=client_id,
            issuer=issuer,
            leeway=60,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as e:
        raise OIDCError(f"The ID token didn't check out: {e}.") from None


def _email(claims: dict[str, Any]) -> str | None:
    # Entra ID often leaves email out; its preferred_username or upn is then the sign-in address.
    for claim in ("email", "preferred_username", "upn"):
        value = claims.get(claim)
        if isinstance(value, str) and "@" in value:
            return value.strip().lower()
    return None


def account_for(conn: Conn, identity: Identity, new_accounts: str) -> int:
    """The account someone signs in to: theirs by identity, then by email, then from an invite, then (if the
    instance allows it) a new Viewer account. Raises OIDCError when there's none for them."""
    user = conn.execute(
        "select id, disabled_at from users where oidc_issuer = %s and oidc_subject = %s",
        (identity.issuer, identity.subject),
    ).fetchone()
    if user is None:
        user = conn.execute(
            "select id, disabled_at, oidc_issuer, oidc_subject from users where email = %s for update",
            (identity.email,),
        ).fetchone()
        if user is not None:
            if user["oidc_subject"] is not None and user["oidc_issuer"] == identity.issuer:
                raise OIDCError(
                    f"Someone else at the provider is already linked to {identity.email}'s account."
                )
            if user["disabled_at"] is None:
                _link(conn, user["id"], identity)
                audit.record(
                    conn, user["id"], "user.oidc_link", "user", user["id"], {"email": identity.email}
                )
    if user is not None:
        if user["disabled_at"] is not None:
            raise OIDCError("Your account is disabled. Ask an admin to enable it.")
        return user["id"]

    invite = conn.execute(
        "select token_hash, role::text as role from invites where email = %s and accepted_at is null"
        " and expires_at > now() order by created_at desc limit 1 for update",
        (identity.email,),
    ).fetchone()
    if invite is None and new_accounts != "viewer":
        raise OIDCError(f"{identity.email} doesn't have an account here. Ask an admin for an invite.")
    role = invite["role"] if invite else "viewer"
    row = conn.execute(
        "insert into users (email, display_name, role, webauthn_id, oidc_issuer, oidc_subject)"
        " values (%s, %s, %s, %s, %s, %s) returning id",
        (identity.email, identity.name, role, secrets.token_bytes(32), identity.issuer, identity.subject),
    ).fetchone()
    assert row is not None
    if invite:
        conn.execute(
            "update invites set accepted_at = now() where email = %s and accepted_at is null",
            (identity.email,),
        )
    audit.record(
        conn, row["id"], "user.invite" if invite else "user.oidc_join", "user", row["id"], {"role": role}
    )
    return row["id"]


def _link(conn: Conn, user_id: int, identity: Identity) -> None:
    conn.execute(
        "update users set oidc_issuer = %s, oidc_subject = %s where id = %s",
        (identity.issuer, identity.subject, user_id),
    )


def finish_test(conn: Conn, login: dict[str, Any], identity: Identity) -> None:
    """An admin's test sign-in worked: link them to that identity and start signing with the key it used."""
    other = conn.execute(
        "select email from users where oidc_issuer = %s and oidc_subject = %s and id <> %s",
        (identity.issuer, identity.subject, login["user_id"]),
    ).fetchone()
    if other is not None:
        raise OIDCError(
            f"That identity at the provider belongs to {other['email']}'s account here. Sign in there as yourself."
        )
    _link(conn, login["user_id"], identity)
    conn.execute(
        "update oidc_keys set verified_at = now() where id = %s and verified_at is null", (login["key_id"],)
    )
    conn.execute("delete from oidc_keys where id < %s", (login["key_id"],))


def finish_setup(conn: Conn, login: dict[str, Any], identity: Identity) -> int:
    """First-install setup through single sign-on: whoever signed in is the first admin, the key they used is the
    one in use, and the instance signs in with the provider from now on. Returns the admin's id."""
    instance = conn.execute("select setup_done_at from instance for update").fetchone()
    if instance is None or instance["setup_done_at"] is not None:
        raise OIDCError("This instance is already set up. Sign in instead.")
    row = conn.execute(
        "insert into users (email, display_name, role, webauthn_id, oidc_issuer, oidc_subject)"
        " values (%s, %s, 'admin', %s, %s, %s) returning id",
        (identity.email, identity.name, secrets.token_bytes(32), identity.issuer, identity.subject),
    ).fetchone()
    assert row is not None
    conn.execute(
        "update oidc_keys set verified_at = now() where id = %s and verified_at is null", (login["key_id"],)
    )
    conn.execute("delete from oidc_keys where id < %s", (login["key_id"],))
    conn.execute("update instance set setup_done_at = now(), setup_code_hash = null, sign_in_method = 'oidc'")
    updates.set_recipient(conn, row["id"], True)
    audit.record(conn, row["id"], "user.setup", "user", row["id"], {"role": "admin", "sign_in": "oidc"})
    return row["id"]


def signed_in(conn: Conn, user_id: int, identity: Identity) -> None:
    """Someone signed in at the provider: note when, for their passkeys, keep their Entra object ID, and bring their
    photo up to date."""
    conn.execute(
        "update users set last_sign_in_at = now(), oidc_signed_in_at = now() where id = %s", (user_id,)
    )
    if identity.object_id:
        # Unless someone else here holds it, which only a mistake at the provider could cause.
        conn.execute(
            "update users set oidc_object_id = %(oid)s where id = %(id)s and not exists"
            " (select 1 from users o where o.oidc_issuer = %(issuer)s and o.oidc_object_id = %(oid)s and o.id <> %(id)s)",
            {"oid": identity.object_id, "id": user_id, "issuer": identity.issuer},
        )
    save_photo(conn, user_id, identity.photo)


def passkey_allowed(conn: Conn, instance: dict[str, Any], user_id: int) -> bool:
    """Whether someone may sign in with a passkey under single sign-on: they signed in at this provider within
    PASSKEY_WINDOW."""
    row = conn.execute(
        "select 1 from users where id = %s and oidc_issuer = %s and oidc_signed_in_at > now() - %s",
        (user_id, instance["oidc_issuer"], PASSKEY_WINDOW),
    ).fetchone()
    return row is not None
