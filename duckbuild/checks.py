"""Validate buttons: checking that a connection's token and the GitHub App are set up right.

Both need a sealed secret, and only the worker can open one, so the web app asks by setting a *_requested_at column
and the worker answers on a thread of its own (worker/checks.py), so a check never waits behind a dbt build.
"""

from typing import Any

from duckbuild import github
from duckbuild.db import Conn
from duckbuild.worker import git

NOTIFY_CHANNEL = "duckbuild_checks"
# A check still running after this long was left by a worker that stopped.
STALE_AFTER = "2 minutes"
STOPPED = "The worker checking this stopped responding. Validate again."

# What the app needs, by GitHub's name for each repository permission. The settings page lists the same ones.
GITHUB_PERMISSIONS = {
    "checks": "write",
    "contents": "read",
    "deployments": "write",
    "metadata": "read",
    "pull_requests": "write",
}
GITHUB_EVENTS = ("pull_request", "push", "release")
_LEVELS = {"read": 1, "write": 2, "admin": 3}
# Why a repository's installation couldn't be read, when GitHub says there's none.
NOT_INSTALLED = "The app isn't installed on it."


# Connections


def request_connection(conn: Conn, connection_id: int) -> None:
    """Ask the worker to sign in with the connection's token and say who it is. Does nothing without a token."""
    conn.execute(
        "update connections set check_requested_at = now() where id = %s and token_secret_id is not null",
        (connection_id,),
    )
    conn.execute(f"notify {NOTIFY_CHANNEL}")


def connection_state(connection: dict[str, Any]) -> str:
    """missing (no token), checking, unchecked, valid or failed."""
    if connection.get("token_secret_id") is None:
        return "missing"
    if connection.get("check_requested_at") or connection.get("check_started_at"):
        return "checking"
    if connection.get("checked_at") is None:
        return "unchecked"
    return "failed" if connection.get("check_error") else "valid"


def account_mismatch(signed_in_as: str, username: str) -> str | None:
    """Why a token that signed in isn't the connection's account, or None when it is."""
    if signed_in_as.strip().lower() == username.strip().lower():
        return None
    return (
        f"The token signs in as {signed_in_as}, not {username}."
        f" Set the username to {signed_in_as}, or use {username}'s token."
    )


# The GitHub App


def request_github(conn: Conn) -> None:
    """Ask the worker to sign in as the GitHub App and compare its settings, and to see again which project
    repositories are public. Only the second happens until the app can sign in."""
    conn.execute(
        "update projects set repo_check_requested_at = now() where repo_url like 'https://github.com/%%'"
    )
    conn.execute(
        "update instance set github_check_requested_at = now()"
        " where github_app_id is not null and github_key_secret_id is not null"
    )
    conn.execute(f"notify {NOTIFY_CHANNEL}")


def github_state(instance: dict[str, Any]) -> str:
    """missing (no app ID or key), checking, unchecked, valid or failed."""
    if not instance.get("github_app_id") or instance.get("github_key_secret_id") is None:
        return "missing"
    if instance.get("github_check_requested_at") or instance.get("github_check_started_at"):
        return "checking"
    found = instance.get("github_check")
    if instance.get("github_checked_at") is None or found is None:
        return "unchecked"
    return "failed" if any(f["ok"] is False for f in found) else "valid"


def finding(name: str, ok: bool | None, detail: str, link: dict[str, str] | None = None) -> dict[str, Any]:
    """One line of a check. `link` is {"label", "href"}: where to go to fix it."""
    out: dict[str, Any] = {"name": name, "ok": ok, "detail": detail}
    if link:
        out["link"] = link
    return out


def missing_permissions(granted: dict[str, str] | None) -> list[str]:
    """The permissions `granted` lacks, as "Checks: write"."""
    granted = granted or {}
    return [
        f"{name.replace('_', ' ').capitalize()}: {level}"
        for name, level in GITHUB_PERMISSIONS.items()
        if _LEVELS.get(granted.get(name, ""), 0) < _LEVELS[level]
    ]


def github_findings(
    app: dict[str, Any],
    hook: dict[str, Any] | None,
    webhook_url: str,
    secret_set: bool,
    last_delivery: dict[str, Any] | None,
    repos: dict[str, dict[str, Any] | str],
) -> list[dict[str, Any]]:
    """Compare what GitHub says about the app with what Duckbuild needs.

    `app` is GET /app, `hook` GET /app/hook/config (None if it couldn't be read), and `repos` each project
    repository's installation (GET /repos/<repo>/installation), or why it couldn't be read.
    """
    out = [finding("App", True, f"Signs in as {app.get('name') or app.get('slug')}.")]

    missing = missing_permissions(app.get("permissions"))
    out.append(
        finding("Permissions", False, "The app is missing " + ", ".join(missing) + ".")
        if missing
        else finding("Permissions", True, "The app has every permission it needs.")
    )
    events = [e for e in GITHUB_EVENTS if e not in (app.get("events") or [])]
    out.append(
        finding(
            "Events",
            False,
            "The app isn't subscribed to "
            + ", ".join(e.replace("_", " ").capitalize() for e in events)
            + ". Subscribing needs the permissions above first.",
        )
        if events
        else finding("Events", True, "Pull request, Push and Release.")
    )

    if hook is None:
        out.append(finding("Webhook", False, "GitHub didn't return the app's webhook settings."))
    elif not hook.get("url"):
        out.append(finding("Webhook", False, f"The app has no webhook URL. Set it to {webhook_url}."))
    elif hook["url"].rstrip("/") != webhook_url.rstrip("/"):
        out.append(finding("Webhook", False, f"The app sends events to {hook['url']}, not {webhook_url}."))
    elif hook.get("content_type") != "json":
        out.append(finding("Webhook", False, "Set the webhook's content type to application/json."))
    else:
        out.append(finding("Webhook", True, f"Events go to {webhook_url}."))

    if not secret_set:
        out.append(finding("Webhook Secret", False, "Make a webhook secret and paste it into the app."))
    elif last_delivery is None:
        out.append(finding("Webhook Secret", None, "Nothing has arrived yet to check it against."))
    elif last_delivery["status"] == "rejected":
        out.append(
            finding("Webhook Secret", False, last_delivery["note"] or "The last delivery was rejected.")
        )
    else:
        out.append(finding("Webhook Secret", True, "The last delivery's signature matched."))

    install = (
        {"label": "Install the App", "href": f"{app['html_url']}/installations/new"}
        if app.get("html_url")
        else None
    )
    for repo, installation in repos.items():
        name = f"Installed on {repo}"
        if isinstance(installation, str):
            out.append(finding(name, False, installation, install if installation == NOT_INSTALLED else None))
            continue
        lacking = missing_permissions(installation.get("permissions"))
        out.append(
            finding(
                name,
                False,
                "The installation hasn't accepted " + ", ".join(lacking) + ". Accept them in its settings.",
            )
            if lacking
            else finding(name, True, f"Installation {installation.get('id')}.")
        )
    if not repos:
        out.append(finding("Repositories", None, "No project builds from a GitHub repository yet."))
    return out


def repo_install(instance: dict[str, Any], repo_url: str | None) -> dict[str, Any] | None:
    """Whether the GitHub App is installed on a project's repository, from the last GitHub check: a state (missing,
    checking, unchecked, valid or failed), and for failed the finding. None for a repository off GitHub."""
    repo = github.repo_full_name(repo_url)
    if repo is None:
        return None
    state = github_state(instance)
    if state in ("missing", "checking"):
        return {"repo": repo, "state": state}
    found = next((f for f in instance.get("github_check") or [] if f["name"] == f"Installed on {repo}"), None)
    if found is None:
        # Checked before the project existed, or the check couldn't sign in as the app and so never got to it.
        return {"repo": repo, "state": "unchecked"}
    return {"repo": repo, "state": "valid" if found["ok"] else "failed", "finding": found}


# Whether a project's jobs can run


def run_blocker(instance: dict[str, Any], project: dict[str, Any]) -> dict[str, Any] | None:
    """Why a project's jobs can't run, or None: {"reason", "link"}.

    Only a private repository on github.com over HTTPS is read as the GitHub App, so only one known to be private,
    whose app is known not to be installed there, stops its runs. A repository not yet checked runs, and a run
    that can't read it fails at checkout as before.
    """
    repo_url = project.get("repo_url") or ""
    if project.get("repo_public") is not False or not git.is_github_https(repo_url):
        return None
    install = repo_install(instance, repo_url)
    if install is None:
        return None
    if install["state"] == "missing":
        return {
            "reason": f"{install['repo']} is private, and {instance.get('name') or 'Duckbuild'} reads it as the GitHub App, which isn't set up.",
            "link": {"label": "Set Up the GitHub App", "href": "/admin/github"},
        }
    if install["state"] == "failed" and install["finding"].get("link"):
        return {
            "reason": f"{install['repo']} is private, and the GitHub App isn't installed on it.",
            "link": install["finding"]["link"],
        }
    return None


def blocker_sentence(blocker: dict[str, Any], base_url: str = "") -> str:
    """A run blocker as one sentence, with where to fix it, for the API and the scheduler's log."""
    href = blocker["link"]["href"]
    return f"{blocker['reason']} {blocker['link']['label']}: {href if href.startswith('http') else base_url + href}"


def project_run_blocker(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """`run_blocker` for a project by id."""
    row = conn.execute(
        "select p.repo_url, p.repo_public, i.github_app_id, i.github_key_secret_id, i.github_check_requested_at,"
        " i.github_check_started_at, i.github_checked_at, i.github_check, i.name"
        " from projects p, instance i where p.id = %s",
        (project_id,),
    ).fetchone()
    return run_blocker(row, row) if row else None


def job_run_blocker(conn: Conn, job_id: int) -> dict[str, Any] | None:
    """`run_blocker` for a job's project."""
    row = conn.execute(
        "select e.project_id from jobs j join environments e on e.id = j.environment_id where j.id = %s",
        (job_id,),
    ).fetchone()
    return project_run_blocker(conn, row["project_id"]) if row else None
