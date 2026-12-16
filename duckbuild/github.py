"""The GitHub App: checking webhook signatures, signing in as the app, and the few API calls CI makes.

Only the worker uses the API client, because only it can open the app's private key.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from duckbuild.worker.git import GITHUB_REPO


class GitHubError(Exception):
    """A GitHub call failed, with a reason a person can act on."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# (method, url, headers, body) -> (status, parsed JSON or None, response headers with lowercase names)
type Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any, Mapping[str, str]]]

NEXT_PAGE = re.compile(r'<([^>]+)>;\s*rel="next"')


def repo_full_name(repo_url: str | None) -> str | None:
    """`owner/name` for a GitHub repository URL, lowercased for comparing; None for anything else."""
    match = GITHUB_REPO.match(repo_url or "")
    return "/".join(match.groups()).lower() if match else None


def commit_url(repo_url: str | None, sha: str | None) -> str | None:
    """A commit's page: on GitHub for a GitHub repository, else the https URL with /commit/<sha> (GitLab, Gitea and
    Bitbucket all answer that); None for an ssh URL off GitHub, which has no web address to derive."""
    if not repo_url or not sha:
        return None
    match = GITHUB_REPO.match(repo_url)
    if match:
        owner, name = match.groups()
        return f"https://github.com/{owner}/{name}/commit/{sha}"
    parts = urlsplit(repo_url)
    if parts.scheme != "https" or not parts.hostname:
        return None
    # Any credentials in the URL stay out of the link.
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    path = parts.path.rstrip("/").removesuffix(".git")
    return f"https://{host}{path}/commit/{sha}"


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Whether `header` (X-Hub-Signature-256) is the HMAC-SHA256 of `body` under `secret`."""
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def private_key(pem: str) -> rsa.RSAPrivateKey:
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except ValueError, TypeError:
        raise GitHubError("That isn't a PEM private key without a passphrase.") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubError("GitHub Apps sign in with an RSA private key.")
    return key


def app_jwt(app_id: str, pem: str, now: float | None = None) -> str:
    """A short-lived token that proves we're the app; it's only good for asking for installation tokens."""
    issued = int(now if now is not None else time.time())
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    # Backdated a minute for clock drift; GitHub allows at most ten minutes.
    claims = _b64(json.dumps({"iat": issued - 60, "exp": issued + 9 * 60, "iss": app_id}).encode())
    signing_input = header + b"." + claims
    signature = private_key(pem).sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return (signing_input + b"." + _b64(signature)).decode()


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            found = {k.lower(): v for k, v in response.headers.items()}
            return response.status, json.loads(raw) if raw else None, found
    except urllib.error.HTTPError as e:
        raw = e.read()
        found = {k.lower(): v for k, v in e.headers.items()}
        try:
            return e.code, json.loads(raw) if raw else None, found
        except ValueError:
            return e.code, {"message": raw.decode(errors="replace")[:200]}, found
    except OSError as e:
        raise GitHubError(f"Couldn't reach GitHub: {e}") from e


class GitHubApp:
    def __init__(
        self,
        api_url: str,
        app_id: str,
        key_pem: str,
        transport: Transport = urllib_transport,
        clock: Callable[[], float] = time.time,
    ):
        self.api_url = api_url
        self.app_id = app_id
        self.key_pem = key_pem
        self.transport = transport
        self.clock = clock
        self._tokens: dict[int, tuple[str, float]] = {}
        self._installations: dict[str, int] = {}

    def _request(self, method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
        return self._send(method, path, token, payload)[0]

    def _send(
        self, method: str, path: str, token: str, payload: dict[str, Any] | None = None
    ) -> tuple[Any, Mapping[str, str]]:
        """The answer and its headers, for a call whose answer comes in pages."""
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "duckbuild",
        }
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        status, data, found = self.transport(method, self.api_url + path, headers, body)
        if status >= 400:
            message = data.get("message") if isinstance(data, dict) else None
            raise GitHubError(
                f"GitHub answered {status} to {method} {path}: {message or 'no reason given'}", status
            )
        return data, found

    def installation_token(self, installation_id: int) -> str:
        cached = self._tokens.get(installation_id)
        if cached and cached[1] > self.clock() + 60:
            return cached[0]
        data = self._request(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            app_jwt(self.app_id, self.key_pem, self.clock()),
        )
        token = data["token"]
        # Tokens last an hour; reuse until a minute before they expire.
        self._tokens[installation_id] = (token, self.clock() + 3600)
        return token

    def repo_installation(self, repo: str) -> int:
        """The installation of this app on a repository. Raises GitHubError if the app isn't installed there."""
        if repo not in self._installations:
            data = self._request(
                "GET", f"/repos/{repo}/installation", app_jwt(self.app_id, self.key_pem, self.clock())
            )
            self._installations[repo] = data["id"]
        return self._installations[repo]

    # For the Validate button

    def app_info(self) -> dict[str, Any]:
        """The app as GitHub has it: name, permissions and events."""
        return self._request("GET", "/app", app_jwt(self.app_id, self.key_pem, self.clock()))

    def hook_config(self) -> dict[str, Any]:
        """The app's webhook settings: URL and content type (never its secret)."""
        return self._request("GET", "/app/hook/config", app_jwt(self.app_id, self.key_pem, self.clock()))

    def set_hook_url(self, url: str) -> None:
        """Send the app's webhooks to a new URL, as when the instance moves to a new host."""
        self._request(
            "PATCH", "/app/hook/config", app_jwt(self.app_id, self.key_pem, self.clock()), {"url": url}
        )

    def hook_deliveries(self, since: datetime) -> list[dict[str, Any]]:
        """The app's webhook deliveries made since a time, newest first, each redelivery listed as one of its own."""
        token = app_jwt(self.app_id, self.key_pem, self.clock())
        found: list[dict[str, Any]] = []
        path: str | None = "/app/hook/deliveries?per_page=100"
        while path:
            page, headers = self._send("GET", path, token)
            for delivery in page or []:
                if datetime.fromisoformat(delivery["delivered_at"]) < since:
                    return found
                found.append(delivery)
            following = NEXT_PAGE.search(headers.get("link", ""))
            path = following.group(1).removeprefix(self.api_url) if following else None
        return found

    def hook_delivery(self, delivery_id: int) -> dict[str, Any]:
        """One delivery in full, with the payload it carried."""
        return self._request(
            "GET", f"/app/hook/deliveries/{delivery_id}", app_jwt(self.app_id, self.key_pem, self.clock())
        )

    def redeliver(self, delivery_id: int) -> None:
        """Have GitHub send a delivery again, with the same delivery id."""
        self._request(
            "POST",
            f"/app/hook/deliveries/{delivery_id}/attempts",
            app_jwt(self.app_id, self.key_pem, self.clock()),
        )

    def installation(self, repo: str) -> dict[str, Any]:
        """The app's installation on a repository, with the permissions it has accepted."""
        return self._request(
            "GET", f"/repos/{repo}/installation", app_jwt(self.app_id, self.key_pem, self.clock())
        )

    def call(
        self, installation_id: int, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        return self._request(method, path, self.installation_token(installation_id), payload)

    # Check runs

    def create_check_run(self, installation_id: int, repo: str, **fields: Any) -> int:
        return self.call(installation_id, "POST", f"/repos/{repo}/check-runs", fields)["id"]

    def update_check_run(self, installation_id: int, repo: str, check_run_id: int, **fields: Any) -> None:
        self.call(installation_id, "PATCH", f"/repos/{repo}/check-runs/{check_run_id}", fields)

    # The pull request comment

    def create_comment(self, installation_id: int, repo: str, number: int, body: str) -> int:
        return self.call(installation_id, "POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})[
            "id"
        ]

    def update_comment(self, installation_id: int, repo: str, comment_id: int, body: str) -> None:
        self.call(installation_id, "PATCH", f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})
