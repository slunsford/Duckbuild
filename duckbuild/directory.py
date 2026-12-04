"""The organization's people, from the identity provider, for inviting them under single sign-on.

Only Entra ID, through Microsoft Graph: the app signs in as itself with the certificate it already has, and looks
people up if an admin there has granted it PERMISSION.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from duckbuild import oidc
from duckbuild.db import Conn
from duckbuild.oidc import OIDCError

PERMISSION = "User.Read.All"
GRAPH_USERS = "https://graph.microsoft.com/v1.0/users"
TIMEOUT = 10


class NotPermitted(OIDCError):
    """The app registration hasn't been granted PERMISSION."""


@dataclass(frozen=True)
class Person:
    name: str
    email: str


def available(instance: dict[str, Any]) -> bool:
    return (
        instance["sign_in_method"] == "oidc"
        and instance["oidc_provider"] == "entra"
        and oidc.configured(instance)
    )


def search(conn: Conn, instance: dict[str, Any], sign_in_key: str | None, text: str) -> list[Person]:
    """People whose name or email address starts with what's typed."""
    text = text.strip().replace("\\", "").replace('"', "")
    params = {"$top": "20"}
    if text:
        fields = ("displayName", "mail", "userPrincipalName")
        params["$search"] = " OR ".join(f'"{field}:{text}"' for field in fields)
    return _people(conn, instance, sign_in_key, params)


def find(conn: Conn, instance: dict[str, Any], sign_in_key: str | None, email: str) -> Person | None:
    """The person with an email address or sign-in name, under the address they sign in here with."""
    quoted = email.replace("'", "''")
    found = _people(
        conn,
        instance,
        sign_in_key,
        {"$filter": f"mail eq '{quoted}' or userPrincipalName eq '{quoted}'", "$top": "2"},
    )
    return found[0] if len(found) == 1 else None


def _people(
    conn: Conn, instance: dict[str, Any], sign_in_key: str | None, params: dict[str, str]
) -> list[Person]:
    query = urllib.parse.urlencode(
        {"$select": "displayName,mail,userPrincipalName,accountEnabled", **params},
        quote_via=urllib.parse.quote,
    )
    token = _token(conn, instance, sign_in_key)
    try:
        rows = graph(f"{GRAPH_USERS}?{query}", token).get("value") or []
    except NotPermitted:
        _tokens.clear()  # A token carries the permissions it was made with, so the next try gets a new one.
        raise
    people = []
    for row in rows:
        if row.get("accountEnabled") is False:
            continue
        # The address the ID token gives, as oidc._email reads it: the email, else the sign-in name.
        email = (row.get("mail") or row.get("userPrincipalName") or "").strip().lower()
        if "@" in email:
            people.append(Person(row.get("displayName") or email, email))
    return people


_tokens: dict[tuple[str, str], tuple[float, str]] = {}


def _token(conn: Conn, instance: dict[str, Any], sign_in_key: str | None) -> str:
    """An access token for the app itself, kept in memory until shortly before it expires."""
    app = (instance["oidc_issuer"], instance["oidc_client_id"])
    cached = _tokens.get(app)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    key = oidc.signing_key(conn)
    if key is None:
        raise OIDCError("There's no certificate in use.")
    endpoint = oidc.discover(instance["oidc_issuer"])["token_endpoint"]
    answer = oidc.fetch(
        endpoint,
        {
            "grant_type": "client_credentials",
            "client_id": instance["oidc_client_id"],
            "scope": "https://graph.microsoft.com/.default",
            "client_assertion_type": oidc.ASSERTION_TYPE,
            "client_assertion": oidc.client_assertion(key, instance["oidc_client_id"], endpoint, sign_in_key),
        },
    )
    token = answer.get("access_token")
    if not isinstance(token, str):
        raise OIDCError("The provider didn't send an access token.")
    _tokens[app] = (time.monotonic() + int(answer.get("expires_in") or 0) - 300, token)
    return token


def graph(url: str, token: str) -> dict[str, Any]:
    """GET from Microsoft Graph, kept to one function so tests can stand in for it."""
    request = urllib.request.Request(
        url,
        # Graph only searches with this header.
        headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise NotPermitted(f"The app registration doesn't have the {PERMISSION} permission.") from None
        raise OIDCError(f"Microsoft Graph said: HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OIDCError(f"Couldn't reach Microsoft Graph: {e}") from None
