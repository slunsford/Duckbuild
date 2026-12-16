"""Runs that ship code, reported to GitHub as deployments.

GitHub then shows each environment's latest deployment on the repository, a history per environment, and on
commits and merged pull requests where they've been deployed. A deployment is a run that ships code: one a
merge, a release or a person started, and a scheduled run only when it ships
a different commit from the environment's last deployment, so refreshing the same code doesn't bury the history.
Pull request runs report as check runs instead. This needs the GitHub App's Deployments permission; without it,
the run says so in its log and carries on.
"""

import logging
from typing import Any

from duckbuild import github, runs
from duckbuild.db import Conn

log = logging.getLogger(__name__)

# Triggers that start a run because code changed or a person asked for it.
SHIPS_CODE = {"git", "manual"}
STATES = {
    "success": "success",
    "failed": "failure",
    "error": "error",
    "cancelled": "error",
    "blocked": "error",
}
# What a run that isn't a job's is doing, as its deployment says.
DOING = {
    "deploy_flights": "Deploying flights",
    "publish_guides": "Publishing guides",
    "publish_dives": "Publishing dives",
}


def _run(conn: Conn, run_id: int) -> dict[str, Any] | None:
    return conn.execute(
        "select r.id, r.number, r.kind, r.trigger, r.status::text as status, r.git_sha, r.git_ref, r.pr_number, r.job_id,"
        " r.environment_id, r.github_deployment_id, r.error, j.name as job_name, e.name as environment_name,"
        " e.slug, e.target_database, e.github_deployments, e.production, p.slug as project_slug,"
        " p.name as project_name, p.repo_url,"
        " (select s.kind from run_steps s where s.run_id = r.id and s.kind not in ('dbt', 'run_flights') order by s.position limit 1) as ships,"
        " (select count(*) from projects) as projects,"
        " (select count(*) from projects x where x.repo_url = p.repo_url) as sharing_repo"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " left join jobs j on j.id = r.job_id where r.id = %s",
        (run_id,),
    ).fetchone()


def reports(conn: Conn, run: dict[str, Any]) -> bool:
    """Whether a run is a deployment."""
    if not run["github_deployments"] or not run["git_sha"] or run["pr_number"] is not None:
        return False
    if run["kind"] != "job":
        return False
    if run["job_id"] is None:
        return run["ships"] is not None
    if run["trigger"] in SHIPS_CODE:
        return True
    last = conn.execute(
        "select git_sha from runs where environment_id = %s and github_deployment_id is not null and id <> %s"
        " order by id desc limit 1",
        (run["environment_id"], run["id"]),
    ).fetchone()
    return last is None or last["git_sha"] != run["git_sha"]


def environment_name(run: dict[str, Any]) -> str:
    """The environment's name in GitHub, with its project's when another project builds from the same repository."""
    if run["sharing_repo"] > 1:
        return f"{run['project_name']} / {run['environment_name']}"
    return run["environment_name"]


def environment_url(run: dict[str, Any], base_url: str) -> str:
    """Where GitHub's View deployment goes: the environment's docs, or its page when it has none."""
    path = run["slug"] if run["projects"] == 1 else f"{run['project_slug']}/{run['slug']}"
    if run["target_database"]:
        return f"{base_url}/docs/{path}/"
    return f"{base_url}/{path}"


def started(conn: Conn, app: github.GitHubApp, run_id: int, base_url: str) -> str | None:
    """Create the run's deployment, marked in progress. Returns a line for the run's log, if there's one to say."""
    run = _run(conn, run_id)
    repo = github.repo_full_name(run["repo_url"] if run else None)
    if run is None or repo is None or not reports(conn, run):
        return None
    what = (
        f"{run['job_name']}, run #{run['number']}"
        if run["job_name"]
        else f"{DOING[run['ships']]}, run #{run['number']}"
    )
    try:
        installation = app.repo_installation(repo)
        deployment = app.call(
            installation,
            "POST",
            f"/repos/{repo}/deployments",
            {
                "ref": run["git_sha"],
                "environment": environment_name(run),
                "description": what[:140],
                # A deployment of a commit whose checks haven't all passed is still what ran.
                "required_contexts": [],
                "auto_merge": False,
                "production_environment": bool(run["production"]),
                "payload": {"run_id": run["id"]},
            },
        )
        conn.execute("update runs set github_deployment_id = %s where id = %s", (deployment["id"], run["id"]))
        _status(app, installation, repo, deployment["id"], "in_progress", run, base_url, "Running")
    except github.GitHubError as e:
        if e.status in (403, 404):
            return (
                "Couldn't report this run to GitHub as a deployment: the GitHub App needs the Deployments"
                " permission (read and write), accepted on its installation."
            )
        return f"Couldn't report this run to GitHub as a deployment: {e}"
    return f"Reported to GitHub as a deployment to {environment_name(run)}."


def finished(conn: Conn, app: github.GitHubApp, run_id: int, base_url: str) -> None:
    """Mark the run's deployment with how the run ended."""
    run = _run(conn, run_id)
    repo = github.repo_full_name(run["repo_url"] if run else None)
    if run is None or repo is None or run["github_deployment_id"] is None or run["status"] not in STATES:
        return
    description = {
        "success": "Succeeded",
        "failed": "Failed",
        "error": (run["error"] or "Stopped with an error")[:140],
        "cancelled": "Cancelled",
        "blocked": (run["error"] or "Blocked")[:140],
    }[run["status"]]
    _status(
        app,
        app.repo_installation(repo),
        repo,
        run["github_deployment_id"],
        STATES[run["status"]],
        run,
        base_url,
        description,
    )


def _status(
    app: github.GitHubApp,
    installation: int,
    repo: str,
    deployment_id: int,
    state: str,
    run: dict[str, Any],
    base_url: str,
    description: str,
) -> None:
    fields: dict[str, Any] = {
        "state": state,
        "log_url": base_url + runs.path(run["project_slug"], run["number"]),
        "description": description,
        # A newer successful deployment marks the earlier ones in the environment inactive.
        "auto_inactive": True,
    }
    if state == "success":
        fields["environment_url"] = environment_url(run, base_url)
    app.call(installation, "POST", f"/repos/{repo}/deployments/{deployment_id}/statuses", fields)
