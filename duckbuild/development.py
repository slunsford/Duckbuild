"""How to develop a project for Duckbuild: a guide for agents, the project's own settings that it depends on, and
what in those settings stops the usual workflow working, each with the admin tool call that would fix it.

Warnings only advise. Nothing here changes a setting: the fix is a call for an admin, or an admin's agent, to make.
"""

from collections import Counter
from pathlib import Path
from typing import Any

from duckbuild import ingest, job_types, local, steps
from duckbuild.db import Conn

HERE = Path(__file__).parent
DEFAULT_KEY = "TARGET_DATABASE"


def guide() -> str:
    """How a repository and its work fit Duckbuild, as Markdown."""
    return (HERE / "development_guide.md").read_text()


def guides_guide() -> str:
    """What Duckbuild reads from a MotherDuck guide in the repository, as Markdown."""
    return (HERE / "guides_guide.md").read_text()


def dives_guide() -> str:
    """What Duckbuild reads from a MotherDuck dive in the repository, as Markdown."""
    return (HERE / "dives_guide.md").read_text()


def environments(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select id, project_id, name, slug, active, production, ref_kind::text as ref_kind, ref_name,"
        " target_database, dbt_schema, raw_database, source_name, flight_database_key"
        " from environments where project_id = %s order by production desc, lower(name)",
        (project_id,),
    ).fetchall()


def jobs(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        "select j.id, j.name, j.enabled, j.on_pull_request, j.on_merges_and_releases, j.steps, j.environment_id,"
        " e.ref_kind::text as ref_kind"
        " from jobs j join environments e on e.id = j.environment_id where e.project_id = %s"
        " order by lower(j.name)",
        (project_id,),
    ).fetchall()


def reads_as(conn: Conn, env: dict[str, Any]) -> list[str]:
    """The names an environment's builds attach raw data under: its own source name, then those of the raw data it
    reads from other environments."""
    return [f["source_name"] for f in ingest.all_read(conn, env) if f.get("source_name")]


def warnings(
    conn: Conn,
    project: dict[str, Any],
    envs: list[dict[str, Any]],
    all_jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """What in a project's settings stops the usual workflow working, each with a fix: a tool and its arguments."""
    active = [e for e in envs if e["active"]]
    by_env = {e["id"]: [j for j in all_jobs if j["environment_id"] == e["id"]] for e in active}
    out = [
        *_source_names(project, active),
        *_database_keys(project, active),
        *_ci_jobs(project, active, by_env),
        *_flight_deploys(project, active, by_env),
        *_local(conn, project),
    ]
    return out


def _warning(problem: str, tool: str, arguments: dict[str, Any], **about: Any) -> dict[str, Any]:
    return {**about, "problem": problem, "fix": {"tool": tool, "arguments": arguments}}


def _source_names(project: dict[str, Any], envs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every environment with flights deploys the same flights, which the same sources read, so they need one name."""
    named = [e for e in envs if e["raw_database"]]
    if len({e["source_name"] for e in named}) < 2:
        return []
    production = next((e for e in named if e["production"]), None)
    counts = Counter(e["source_name"] for e in named)
    name = production["source_name"] if production else counts.most_common(1)[0][0]
    others = ", ".join(f"{e['name']} {e['source_name']}" for e in named)
    return [
        _warning(
            f"{e['name']} calls its raw database {e['source_name']}, but dbt sources can use one name in every"
            f" environment ({others}). Sources should say database: {name}.",
            "update_environment",
            {"project": project["slug"], "environment": e["slug"], "source_name": name},
            environment=e["slug"],
        )
        for e in named
        if e["source_name"] != name
    ]


def _database_keys(project: dict[str, Any], envs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        _warning(
            f"{e['name']} has no database config key, so a deploy doesn't point its flights at {e['raw_database']}"
            " and pull requests can't run them against a clone.",
            "update_environment",
            {"project": project["slug"], "environment": e["slug"], "flight_database_key": DEFAULT_KEY},
            environment=e["slug"],
        )
        for e in envs
        if e["raw_database"] and not e["flight_database_key"]
    ]


def _kinds(job: dict[str, Any]) -> list[str | None]:
    return [steps.kind_of(line) for line in steps.lines(job["steps"])]


def _ci_steps(env: dict[str, Any], lines: list[str]) -> list[str]:
    """A CI job's steps with what checks and runs the pull request's flights put in front of its first dbt step."""
    kinds = [steps.kind_of(line) for line in lines]
    add = [
        *(["check flights"] if steps.CHECK_FLIGHTS not in kinds else []),
        *(["run flights --changed"] if steps.RUN_FLIGHTS not in kinds and env["flight_database_key"] else []),
    ]
    first = next(
        (i for i, k in enumerate(kinds) if k not in (steps.CHECK_FLIGHTS, steps.RUN_FLIGHTS)), len(lines)
    )
    # Check Flights goes first of all, and Run Flights after whatever flight steps are there already.
    if "check flights" in add:
        lines, first = ["check flights", *lines], first + 1
    if "run flights --changed" in add:
        lines = [*lines[:first], "run flights --changed", *lines[first:]]
    return lines


def _ci_jobs(
    project: dict[str, Any], envs: list[dict[str, Any]], by_env: dict[int, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    out = []
    ci_jobs = [j for e in envs for j in by_env[e["id"]] if j["on_pull_request"]]
    if not ci_jobs:
        # Pull requests merge into an environment that follows a branch: staging rather than production, if both do.
        takers = [e for e in envs if e["target_database"] and job_types.takes_pull_requests(e)]
        env = next((e for e in takers if not e["production"]), takers[0] if takers else None)
        if env:
            values = job_types.starting_values(job_types.CI, env)
            out.append(
                _warning(
                    "No job runs on pull requests, so nothing builds or checks a change before it merges.",
                    "create_job",
                    {
                        "project": project["slug"],
                        "environment": env["slug"],
                        "name": values["name"],
                        "steps": values["steps"],
                        "on_pull_request": True,
                    },
                    environment=env["slug"],
                )
            )
    for env in envs:
        if not env["raw_database"]:
            continue
        for job in by_env[env["id"]]:
            if not job["on_pull_request"]:
                continue
            lines = steps.lines(job["steps"])
            fixed = _ci_steps(env, lines)
            if fixed == lines:
                continue
            missing = [
                label
                for kind, label in (
                    (steps.CHECK_FLIGHTS, "check what deploying a pull request's flights would change"),
                    (steps.RUN_FLIGHTS, "run the flights a pull request changes"),
                )
                if kind not in _kinds(job) and kind in {steps.kind_of(line) for line in fixed}
            ]
            out.append(
                _warning(
                    f"{job['name']} doesn't {' or '.join(missing)}, so a flight's change reaches {env['name']}"
                    " untested.",
                    "update_job",
                    {"job_id": job["id"], "steps": fixed},
                    environment=env["slug"],
                    job_id=job["id"],
                )
            )
    return out


def _flight_deploys(
    project: dict[str, Any], envs: list[dict[str, Any]], by_env: dict[int, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """An environment with flights whose merge or release job doesn't deploy them deploys them only by hand."""
    out = []
    for env in envs:
        if not env["raw_database"]:
            continue
        env_jobs = by_env[env["id"]]
        if any(steps.DEPLOY_FLIGHTS in _kinds(j) for j in env_jobs):
            continue
        shipping = next((j for j in env_jobs if j["on_merges_and_releases"]), None)
        problem = (
            f"No job deploys {env['name']}'s flights, so they change only when someone deploys them by hand."
        )
        if shipping:
            lines = steps.lines(shipping["steps"])
            fixed = [
                "deploy flights",
                *([] if steps.RUN_FLIGHTS in _kinds(shipping) else ["run flights --changed"]),
            ]
            out.append(
                _warning(
                    problem,
                    "update_job",
                    {"job_id": shipping["id"], "steps": [*fixed, *lines]},
                    environment=env["slug"],
                    job_id=shipping["id"],
                )
            )
            continue
        kind = job_types.git_kind(env) or job_types.RELEASE
        values = job_types.starting_values(kind, env)
        out.append(
            _warning(
                problem,
                "create_job",
                {
                    "project": project["slug"],
                    "environment": env["slug"],
                    "name": values["name"],
                    "steps": values["steps"],
                    "on_merges_and_releases": True,
                },
                environment=env["slug"],
            )
        )
    return out


def _local(conn: Conn, project: dict[str, Any]) -> list[dict[str, Any]]:
    if ingest.targets(conn, project["id"]):
        return []
    targets = [
        {
            "name": t["name"],
            "builds_into": t["builds_into"],
            "database": t["database"],
            "default": t["is_default"],
            "source_databases": local.describe_sources(conn, project["id"], t["sources"]),
        }
        for t in local.new_targets(conn, project["id"])
    ]
    return [
        _warning(
            "Local development isn't set up, so developers have no profile that reads the project's raw data under"
            " its source names.",
            "update_local_development",
            {"project": project["slug"], "targets": targets},
        )
    ]
