"""The tools: reading Duckbuild's settings and runs, operating jobs, and (with an admin token) changing them.

Each takes a project and an environment by slug, or just the environment while there's one project, and returns
JSON with the human-readable fields first. Writes go through the same code as the UI (`operations`, and the forms'
own validation), and are recorded in the audit log with the token that made them.

The semantic layer's query tools (list_metrics, query_metrics, …) are in semantic_tools and the docs' in docs_tools,
registered with these. A tool a viewer's token may call has a `_for_viewers` twin that returns only what viewers see.
"""

import json
import time
from collections.abc import Callable
from typing import Any

from psycopg import errors
from starlette.datastructures import FormData, UploadFile

from duckbuild import (
    alerts,
    branding,
    cadence,
    checks,
    ci,
    development,
    diff_queries,
    diffs,
    flight_starts,
    ingest,
    job_types,
    landings,
    local,
    moves,
    operations,
    reconcile,
    run_artifacts,
    runs,
    schedules,
    steps,
    tasks,
    updates,
)
from duckbuild import flights as flights_module
from duckbuild.api.registry import Call, ToolError, tool
from duckbuild.docs import content as docs_content
from duckbuild.schedules import ScheduleError
from duckbuild.web import ansi, health, portable, results, routes_local, routes_projects
from duckbuild.web import routes_environments as environments
from duckbuild.web.routes_runs import check_job, check_schedules_allowed, kept, validate_job
from duckbuild.web.routes_webhooks import job_webhook_names, webhooks_for

PROJECT = {
    "type": "string",
    "description": "The project's slug. May be left out while the token reaches one project.",
    "examples": ["analytics"],
}
ENVIRONMENT = {"type": "string", "description": "The environment's slug, e.g. prod.", "examples": ["prod"]}
JOB_ID = {"type": "integer", "description": "The job's id, from list_jobs.", "examples": [12]}
RUN = {
    "type": "integer",
    "description": "The run's number in its project (19 for Run #19), from list_runs.",
    "examples": [19],
}
LIMIT = {"type": "integer", "description": "How many to return, 1 to 100. Default 20."}

FOLLOWS = {
    "release": "latest release",
    "prerelease": "latest release or prerelease",
    "branch": "branch",
    "tag": "tag",
}


# Looking things up


def _project(call: Call, slug: str | None) -> dict[str, Any]:
    """A project by slug, or the only one. A token limited to some projects sees no others, not even their names."""
    projects = [
        p
        for p in call.conn.execute(
            "select id, slug, name, repo_url, dbt_project_dir from projects order by slug"
        ).fetchall()
        if call.identity.sees(p["id"])
    ]
    if slug:
        found = next((p for p in projects if p["slug"] == slug), None)
        if found is None:
            raise ToolError("not_found", f"There's no project {slug}. list_projects shows them.")
        return found
    if len(projects) == 1:
        return projects[0]
    if not projects:
        raise ToolError("not_found", "There are no projects yet.")
    raise ToolError("invalid", f"Name the project: one of {', '.join(p['slug'] for p in projects)}.")


# What a tool can need of an environment: the column that has it, and how to say it's missing.
NEEDS = {
    "dbt": ("target_database", "has no target database, so dbt doesn't build there"),
    "flights": ("raw_database", "has no raw database, so it has no flights"),
}


def _environment(call: Call, needs: str | None = None) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    slug = call.text("environment")
    env = call.conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, p.slug as project_slug, p.name as project_name,"
        " p.flights_dir, p.guides_dir, p.dives_dir, c.name as connection_name, c.username, s.hint as token_hint"
        " from environments e join projects p on p.id = e.project_id join connections c on c.id = e.connection_id"
        " left join secrets s on s.id = c.token_secret_id where e.project_id = %s and e.slug = %s",
        (project["id"], slug),
    ).fetchone()
    if env is None:
        raise ToolError(
            "not_found", f"{project['name']} has no environment {slug}. list_environments shows them."
        )
    if needs in NEEDS and env[NEEDS[needs][0]] is None:
        raise ToolError("invalid", f"{env['name']} {NEEDS[needs][1]}.")
    return env


def _job(call: Call, job_id: int) -> dict[str, Any]:
    job = call.conn.execute(
        "select j.*, e.slug as environment_slug, e.name as environment_name, e.project_id, e.ref_kind::text as ref_kind,"
        " p.slug as project_slug"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " where j.id = %s",
        (job_id,),
    ).fetchone()
    if job is None or not call.identity.sees(job["project_id"]):
        raise ToolError("not_found", f"There's no job {job_id}. list_jobs shows them.")
    return job


def _run(call: Call, number: int) -> dict[str, Any]:
    """A run of the project named, or of the only one, by its number there."""
    project = _project(call, call.text("project"))
    run = call.conn.execute(
        "select r.*, r.status::text as status, e.slug as environment_slug, e.name as environment_name,"
        " p.slug as project_slug, p.name as project_name, j.name as job_name, u.display_name as triggered_by_name"
        " from runs r join environments e on e.id = r.environment_id join projects p on p.id = e.project_id"
        " left join jobs j on j.id = r.job_id left join users u on u.id = r.triggered_by"
        " where r.project_id = %s and r.number = %s",
        (project["id"], number),
    ).fetchone()
    if run is None:
        raise ToolError("not_found", f"{project['name']} has no run {number}. list_runs shows them.")
    return run


def _run_url(call: Call, project_slug: str, number: int) -> str:
    return _url(call, runs.path(project_slug, number))


def _queued(call: Call, run_id: int) -> dict[str, Any]:
    """A run just queued: its number and its page."""
    run = runs.numbered(call.conn, run_id)
    return {"run": run["number"], "url": _url(call, run["path"])}


def _url(call: Call, path: str) -> str:
    return f"{call.settings.base_url}{path}"


def _visible_source(call: Call, source: str | None) -> str | None:
    """A source database, without naming an environment in a project the token can't see."""
    project, _, _ = (source or "").partition("/")
    if (
        not source
        or "/" not in source
        or source.startswith("md:")
        or source.endswith(".duckdb")
        or " " in source
    ):
        return source
    row = call.conn.execute("select id from projects where slug = %s", (project,)).fetchone()
    return source if row and call.identity.sees(row["id"]) else "another project"


def _follows(env: dict[str, Any]) -> str:
    return f"{FOLLOWS[env['ref_kind']]} {env['ref_name']}" if env["ref_name"] else FOLLOWS[env["ref_kind"]]


def _limit(call: Call) -> int:
    return call.number("limit", 20, 1, 100) or 20


# Writing docs pages


@tool(
    "get_pages_guide",
    "read",
    "Get the Guide to Writing Docs Pages",
    "How to write the hand-written pages published with a project's docs, as Markdown: files and paths, links,"
    " callouts, figures, tables, collapsible sections, badges, cards and columns, and what's removed. Read it"
    " before writing or changing a file in a project's pages directory.",
    read_only=True,
    idempotent=True,
)
def get_pages_guide(call: Call) -> dict[str, Any]:
    return {"guide": branding.named(docs_content.pages_guide(), branding.instance_name(call.conn))}


@tool(
    "get_flights_guide",
    "read",
    "Get the Guide to Writing Flights",
    "What {{app}} reads from a flight in the repository: its files and flight.metadata.json, the config key that"
    " names its database, pull request runs, and the @flight-run lines that say which tables it loaded and how"
    " many rows, which decide what a job building what landed builds. Read it before writing or changing a flight.",
    read_only=True,
    idempotent=True,
)
def get_flights_guide(call: Call) -> dict[str, Any]:
    return {"guide": branding.named(flights_module.guide(), branding.instance_name(call.conn))}


@tool(
    "get_guides_guide",
    "read",
    "Get the Guide to Writing MotherDuck Guides",
    "What {{app}} reads from a MotherDuck guide in the repository, as Markdown: files and topics, front matter,"
    " references, [[title]] mentions, and how they're checked, published and previewed in pull requests. Read it"
    " before writing or changing a file in a project's guides directory.",
    read_only=True,
    idempotent=True,
)
def get_guides_guide(call: Call) -> dict[str, Any]:
    return {"guide": branding.named(development.guides_guide(), branding.instance_name(call.conn))}


@tool(
    "get_dives_guide",
    "read",
    "Get the Guide to Writing Dives",
    "What {{app}} reads from a MotherDuck dive in the repository, as Markdown: its folder, dive.metadata.json,"
    " REQUIRED_DATABASES, how its queries are checked, and how it's published and previewed in pull requests. Read"
    " it before writing or changing a dive in a project's dives directory.",
    read_only=True,
    idempotent=True,
)
def get_dives_guide(call: Call) -> dict[str, Any]:
    return {"guide": branding.named(development.dives_guide(), branding.instance_name(call.conn))}


@tool(
    "get_development_guide",
    "read",
    "Get the Guide to Developing a Project",
    "How a dbt repository and its work fit {{app}}, as Markdown: what's code and what's settings, the repository's"
    " directories, how sources name raw data, developing locally, job steps, pull requests, merges and releases."
    " With it, the project's own settings the work depends on (directories, each environment's databases and source"
    " name, jobs and their steps, local targets) and warnings about settings that stop that workflow working, each"
    " with the admin tool call that would fix it. Nothing is changed. Read it before setting up or changing a"
    " project's sources, CI, jobs or local development.",
    {"project": PROJECT},
    read_only=True,
)
def get_development_guide(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    row = call.conn.execute(
        "select flights_dir, guides_dir, dives_dir, pages_dir from projects where id = %s", (project["id"],)
    ).fetchone()
    assert row is not None
    envs = development.environments(call.conn, project["id"])
    names = {e["id"]: e["slug"] for e in envs}
    jobs = development.jobs(call.conn, project["id"])
    found = development.warnings(call.conn, project, envs, jobs)
    return {
        "project": {
            "slug": project["slug"],
            "name": project["name"],
            "repository": project["repo_url"],
            "dbt_project_dir": project["dbt_project_dir"],
            "flights_dir": row["flights_dir"],
            "guides_dir": row["guides_dir"],
            "dives_dir": row["dives_dir"],
            "pages_dir": row["pages_dir"],
        },
        "environments": [
            {
                "name": e["name"],
                "slug": e["slug"],
                "active": e["active"],
                "production": e["production"],
                "follows": _follows(e),
                "database": e["target_database"],
                "schema": e["dbt_schema"],
                "raw_database": e["raw_database"],
                "source_name": e["source_name"],
                "flight_database_key": e["flight_database_key"],
                "reads_raw_data_as": development.reads_as(call.conn, e) if e["target_database"] else [],
            }
            for e in envs
        ],
        "jobs": [
            {
                "id": j["id"],
                "name": j["name"],
                "environment": names[j["environment_id"]],
                "type": job_types.label(j) or "Scheduled",
                "enabled": j["enabled"],
                "steps": steps.lines(j["steps"]),
            }
            for j in jobs
        ],
        "local_targets": [
            {k: t[k] for k in ("name", "default", "builds_into", "database", "schema")}
            for t in local.describe_targets(call.conn, project["id"])
        ],
        "warnings": found,
        **(
            {
                "fixes": "Each warning's fix is a call for an admin token to make, after checking it with the person."
            }
            if found
            else {}
        ),
        "guide": branding.named(development.guide(), branding.instance_name(call.conn)),
    }


# Projects, environments and connections


def _projects_for_viewers(call: Call) -> dict[str, Any]:
    rows = call.conn.execute(
        "select p.id, p.name, p.slug, (select count(*) from environments e where e.project_id = p.id"
        "   and e.for_viewers and e.active) as environments from projects p order by lower(p.name)"
    ).fetchall()
    out = [{k: v for k, v in r.items() if k != "id"} for r in rows if call.identity.sees(r["id"])]
    return {"projects": out, "total": len(out)}


@tool(
    "list_projects",
    "read",
    "List Projects",
    "Every project on the instance: one dbt repository each, with its environments counted and its alert recipients."
    " A viewer's token gets each one's name, slug and how many environments are visible to viewers.",
    read_only=True,
    viewers=_projects_for_viewers,
)
def list_projects(call: Call) -> dict[str, Any]:
    rows = [
        {k: v for k, v in r.items() if k != "id"}
        for r in call.conn.execute(
            "select p.id, p.name, p.slug, p.repo_url as repository, p.dbt_project_dir,"
            " (select count(*) from environments e where e.project_id = p.id) as environments,"
            " array(select r.email from alert_recipients r where r.project_id = p.id order by lower(r.email))"
            " as alert_recipients"
            " from projects p order by lower(p.name)"
        ).fetchall()
        if call.identity.sees(r["id"])
    ]
    return {"projects": rows, "total": len(rows)}


def _environments_for_viewers(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    out = [
        {
            "name": e["name"],
            "slug": e["slug"],
            "last_built_at": e["last_built"],
            "raw_data_landed_at": e["raw_landed"],
        }
        for e in health.environments(call.conn, project["id"])
    ]
    return {"project": project["slug"], "environments": out, "total": len(out)}


@tool(
    "list_environments",
    "read",
    "List Environments",
    "A project's environments, whose jobs deploy flights that write to a raw database, build into a target database"
    " with dbt, and publish guides and dives to MotherDuck. Where developers build on their own machines is in"
    " get_local_development. A viewer's token gets the environments visible to viewers, each with when its data was"
    " last built and its raw data last landed.",
    {"project": PROJECT},
    read_only=True,
    viewers=_environments_for_viewers,
)
def list_environments(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    rows = call.conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, c.name as connection_name, c.username,"
        " c.token_secret_id is not null as token_set"
        " from environments e join connections c on c.id = e.connection_id where e.project_id = %s"
        " order by e.production desc, lower(e.name)",
        (project["id"],),
    ).fetchall()
    out = []
    for e in rows:
        reads = ingest.others_read(call.conn, e)
        out.append(
            {
                "name": e["name"],
                "slug": e["slug"],
                "active": e["active"],
                "follows": _follows(e),
                "database": e["target_database"],
                "raw_database": e["raw_database"],
                "schema": e["dbt_schema"],
                "connection": e["connection_name"],
                "username": e["username"],
                "token_set": e["token_set"],
                "reads_raw_data_from": [
                    f["slug"] if call.identity.sees(f["project_id"]) else "another project" for f in reads
                ],
                "url": _url(call, f"/{project['slug']}/{e['slug']}"),
            }
        )
    return {"project": project["slug"], "environments": out, "total": len(out)}


@tool(
    "get_environment",
    "read",
    "Get an Environment",
    "An environment's settings: what it follows, its connection (never the token, only its last four characters),"
    " where it builds, its dbt target and version, the source databases it reads, its alert recipients"
    ", the webhooks its jobs can call, and its jobs.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=True,
)
def get_environment(call: Call) -> dict[str, Any]:
    env = _environment(call)
    out: dict[str, Any] = {
        "name": env["name"],
        "slug": env["slug"],
        "project": env["project_slug"],
        "follows": _follows(env),
        "database": env["target_database"],
        "schema": env["dbt_schema"],
        "raw_database": env["raw_database"],
    }
    out["connection"] = {
        "name": env["connection_name"],
        "username": env["username"],
        "token": f"••••{env['token_hint']}" if env["token_hint"] else None,
    }
    out |= {
        "active": env["active"],
        "production": env["production"],
        "for_viewers": env["for_viewers"],
        "github_deployments": env["github_deployments"],
    }
    if env["target_database"]:
        out |= {
            "dbt_target": env["dbt_target"],
            "dbt_version": env["dbt_version"] or "newest MotherDuck supports",
        }
    if env["raw_database"]:
        out |= {
            "source_name": env["source_name"],
            "flight_database_key": env["flight_database_key"],
            "snapshot_keep_days": env["snapshot_keep_days"],
            "deploy_without_snapshot": env["deploy_without_snapshot"],
            "pr_flight_minutes": env["pr_flight_minutes"],
            "flight_check_minutes": env["flight_check_minutes"],
        }
    if env["target_database"]:
        out["source_databases"] = [
            {**x, "source": _visible_source(call, x["source"])}
            for x in local.describe_sources(
                call.conn, env["project_id"], ingest.sources(call.conn, env["id"])
            )
        ]
    out["alert_recipients"] = [
        r["email"]
        for r in call.conn.execute(
            "select email from alert_recipients where environment_id = %s order by lower(email)", (env["id"],)
        )
    ]
    out["webhooks"] = [
        {
            "name": h["name"],
            "when": h["fires_on"],
            "host": h["host"],
            "jobs": h["job_names"],
            "last_call": h["last_status"],
            "last_call_run": h["last_run_number"],
        }
        for h in webhooks_for(call.conn, env["id"])
    ]
    out["jobs"] = call.conn.execute(
        "select id, name, enabled from jobs where environment_id = %s order by name", (env["id"],)
    ).fetchall()
    out["url"] = _url(call, f"/{env['project_slug']}/{env['slug']}")
    return out


@tool(
    "get_local_development",
    "read",
    "Get Local Development Settings",
    "Where a project's developers build on their own machines: the targets of the profiles.yml they download, the"
    " source databases each reads, its threads and profile name, and the MotherDuck users and roles granted what the"
    " targets read. Without targets, it isn't set up. get_local_profile gives the profile itself.",
    {"project": PROJECT},
    read_only=True,
)
def get_local_development(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    found = local.settings(call.conn, project["id"])
    return {
        "project": project["slug"],
        "targets": [
            {
                **t,
                "source_databases": [
                    {**s, "source": _visible_source(call, s["source"])} for s in t["source_databases"]
                ],
            }
            for t in local.describe_targets(call.conn, project["id"])
        ],
        "threads": found["threads"],
        "profile_name": found["profile_name"],
        "developers": [
            {"type": d["grantee_type"], "name": d["grantee"]}
            for d in ingest.developers(call.conn, project["id"])
        ],
        "url": _url(call, f"/admin/projects/{project['slug']}/local"),
    }


@tool(
    "get_local_profile",
    "read",
    "Get a Developer's dbt Profile",
    "The profiles.yml a project generates for developing on your own machine, and how to set it up:"
    " where the file goes, the MOTHERDUCK_TOKEN variable it reads, the CREATE DATABASE for the MotherDuck target,"
    " the targets and which is the default, and the dbt version to install. `entry` is the profile alone, to merge"
    " into an existing profiles.yml instead of overwriting one that holds other projects. Holds no secret.",
    {"project": PROJECT},
    read_only=True,
)
def get_local_profile(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    built = local.build(call.conn, project["id"])
    if built is None:
        raise ToolError(
            "not_found",
            f"Local development isn't set up in {project['name']}. An admin can do it with"
            " update_local_development or in the project's settings.",
        )
    return {
        "project": project["slug"],
        "profile_name": built["profile_name"],
        "path": built["path"],
        "token_variable": built["token_variable"],
        "default_target": built["default_target"],
        "targets": [
            {
                **{k: t[k] for k in ("name", "path", "where", "default")},
                "sources": [{"alias": s["alias"], "path": s["source"]} for s in t["sources"]],
            }
            for t in built["targets"]
        ],
        "source_files": built["source_files"],
        "create_database": built["create_database"],
        "dbt_version": built["dbt_version"],
        "deployed_dbt_versions": built["deployed"],
        "notes": built["notes"],
        "gitignore": ["*.duckdb", "*.duckdb.wal"] if built["file_target"] else [],
        "settings_changed_at": built["changed_at"],
        "entry": built["entry"],
        "file": built["file"],
    }


@tool(
    "list_connections",
    "read",
    "List Connections",
    "MotherDuck accounts environments run as, by name, organization and username, with whether a"
    " token is set and what the last Validate check found. Never the token.",
    read_only=True,
)
def list_connections(call: Call) -> dict[str, Any]:
    """Connections are shared across projects; a token limited to some projects sees only the ones they use."""
    projects = None if call.identity.projects is None else list(call.identity.projects)
    rows = call.conn.execute(
        "select c.name, c.organization, c.username, c.token_secret_id is not null as token_set,"
        " c.token_secret_id, c.check_requested_at, c.check_started_at, c.checked_at, c.checked_as, c.check_error,"
        " (select count(*) from environments e where e.connection_id = c.id"
        "   and (%(p)s::bigint[] is null or e.project_id = any(%(p)s))) as environments"
        " from connections c where %(p)s::bigint[] is null or exists (select 1 from environments e"
        "   where e.connection_id = c.id and e.project_id = any(%(p)s))"
        " order by lower(c.organization) nulls last, lower(c.name)",
        {"p": projects},
    ).fetchall()
    hidden = ("token_secret_id", "check_requested_at", "check_started_at")
    out = [
        {k: v for k, v in r.items() if k not in hidden} | {"token_check": checks.connection_state(r)}
        for r in rows
    ]
    return {"connections": out, "total": len(out)}


# Jobs


def _schedules(call: Call, job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": s["id"],
            "description": schedules.describe(s["cron"]),
            "cron": s["cron"],
            "timezone": s["timezone"],
            "paused": not s["enabled"],
            "next_run_at": s["next_run_at"] if s["enabled"] and not job["schedules_paused"] else None,
        }
        for s in call.conn.execute("select * from job_schedules where job_id = %s order by id", (job["id"],))
    ]


def _jobs_for_viewers(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    slug = call.text("environment")
    jobs = [
        {
            "id": j["id"],
            "name": j["name"],
            "environment": e["slug"],
            "next_run_at": j["next_run_at"],
            "last_run": {
                "number": j["last_number"],
                "status": j["last_status"],
                "finished_at": j["last_finished"],
            }
            if j["last_id"]
            else None,
            "last_success": {"number": j["ok_number"], "finished_at": j["last_success"]}
            if j["ok_id"]
            else None,
        }
        for e in health.environments(call.conn, project["id"])
        if slug in (None, e["slug"])
        for j in e["jobs"]
    ]
    return {"project": project["slug"], "jobs": jobs, "total": len(jobs)}


@tool(
    "list_jobs",
    "read",
    "List Jobs",
    "A project's jobs, optionally in one environment, with when each runs next and how it last went. An inactive"
    " environment's jobs are listed only when it's named. A viewer's token gets the enabled jobs that build the"
    " environments visible to viewers, each with its last run, last success and next run.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    read_only=True,
    viewers=_jobs_for_viewers,
)
def list_jobs(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    rows = call.conn.execute(
        "select j.*, e.slug as environment_slug, e.name as environment_name, e.ref_kind::text as ref_kind,"
        " (select min(s.next_run_at) from job_schedules s where s.job_id = j.id and s.enabled"
        "   and not j.schedules_paused) as next_run_at,"
        " last.number as last_run_number, last.status as last_run_status"
        " from jobs j join environments e on e.id = j.environment_id"
        " left join lateral (select number, status::text as status from runs r where r.job_id = j.id"
        "   order by id desc limit 1) last on true"
        " where e.project_id = %(p)s and (%(env)s::text is null or e.slug = %(env)s)"
        # An inactive environment's jobs only when it's named.
        " and (e.active or e.slug = %(env)s) order by e.name, j.name",
        {"p": project["id"], "env": call.text("environment")},
    ).fetchall()
    jobs = [
        {
            "id": j["id"],
            "name": j["name"],
            "environment": j["environment_slug"],
            "type": job_types.label(j) or "Scheduled",
            "enabled": j["enabled"],
            "failing": j["alert_state"] == "failing",
            "next_run_at": j["next_run_at"] if j["enabled"] else None,
            "last_run": {"number": j["last_run_number"], "status": j["last_run_status"]}
            if j["last_run_number"]
            else None,
        }
        for j in rows
    ]
    return {"project": project["slug"], "jobs": jobs, "total": len(jobs)}


@tool(
    "get_job",
    "read",
    "Get a Job",
    "A job's steps, triggers, schedules, blackout windows, alert state and recipients, webhooks, and its trigger log with the"
    " reason for every skipped trigger.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=True,
)
def get_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    blackouts = [
        schedules.Blackout(b["timezone"], b["days"], b["starts_at"], b["ends_at"]).label()
        for b in call.conn.execute(
            "select timezone, days::text as days, starts_at, ends_at from job_blackouts where job_id = %s"
            " order by starts_at",
            (job["id"],),
        )
    ]
    recipients = [
        r["email"]
        for r in call.conn.execute(
            "select email from alert_recipients where job_id = %s order by lower(email)", (job["id"],)
        )
    ]
    inherited = [
        r["email"]
        for r in call.conn.execute(
            "select email from alert_recipients where environment_id = %s order by lower(email)",
            (job["environment_id"],),
        )
    ]
    project_recipients = [
        r["email"]
        for r in call.conn.execute(
            "select r.email from alert_recipients r join environments e on e.project_id = r.project_id"
            " where e.id = %s order by lower(r.email)",
            (job["environment_id"],),
        )
    ]
    hooks = [
        {"name": h["name"], "when": h["fires_on"], "host": h["host"]}
        for h in job_webhook_names(call.conn, job["id"])
    ]
    log = call.conn.execute(
        "select t.at, t.kind, t.outcome, t.reason, r.number as run, t.due_at from trigger_log t"
        " left join runs r on r.id = t.run_id where t.job_id = %s order by t.id desc limit 30",
        (job["id"],),
    ).fetchall()
    return {
        "id": job["id"],
        "name": job["name"],
        "environment": job["environment_slug"],
        "project": job["project_slug"],
        "type": job_types.label(job) or "Scheduled",
        "enabled": job["enabled"],
        "steps": [_shown_step(line) for line in steps.lines(job["steps"])],
        "triggers": {
            "pull_requests": job["on_pull_request"],
            "pull_request_builds_into": job["pr_isolation"] if job["on_pull_request"] else None,
            "diff_sample_rows": job["diff_samples"] if job["on_pull_request"] else None,
            "diff_skip_time_columns": job["diff_skip_time_columns"] if job["on_pull_request"] else None,
            "merges_and_releases": job["on_merges_and_releases"],
            "landed_only": job["landed_only"],
            "other_sources": job["other_sources"] if job["landed_only"] else None,
        },
        "schedules_paused": job["schedules_paused"],
        "schedules": _schedules(call, job),
        "blackout_windows": blackouts,
        "alerts": {
            "state": job["alert_state"],
            "recipients": recipients,
            "environment_recipients": inherited,
            "project_recipients": project_recipients,
        },
        "webhooks": hooks,
        "trigger_log": log,
        "url": _url(call, f"/jobs/{job['id']}"),
    }


def _shown_step(line: str) -> str:
    """A step as the tools show it, which create_job and update_job take back: a whole dbt command, or what it does."""
    return line if steps.kind_of(line) else f"dbt {line}"


# Runs


def _run_summary(call: Call, r: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": r["number"],
        "status": r["status"],
        "job": r["job_name"],
        "job_id": r["job_id"],
        "environment": r["environment_slug"],
        "trigger": r["trigger"],
        "pull_request": r["pr_number"],
        "git_sha": r["git_sha"],
        "queued_at": r["queued_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "url": _run_url(call, r["project_slug"], r["number"]),
    }


def _run_for_viewers(call: Call, r: dict[str, Any]) -> dict[str, Any]:
    """A run as its summary page shows it to a viewer: no trigger, commit, steps or error."""
    return {
        "number": r["number"],
        "status": r["status"],
        "job": r["job_name"],
        "job_id": r["job_id"],
        "environment": r["environment_slug"],
        "queued_at": r["queued_at"],
        "started_at": r["started_at"],
        "finished_at": r["finished_at"],
        "url": _run_url(call, r["project_slug"], r["number"]),
    }


def _runs_for_viewers(call: Call) -> dict[str, Any]:
    # Jobs' own runs, not commands someone ran or checks of pull requests.
    return _list_runs(
        call, f" and e.active and {health.VISIBLE_RUN_SQL} and not j.on_pull_request", _run_for_viewers
    )


@tool(
    "list_runs",
    "read",
    "List Runs",
    "A project's runs, newest first, filtered by environment, job, status or pull request. An inactive"
    " environment's runs are listed only when it or its job is named. Pass the returned `next` as `before` for the"
    " page after. A viewer's token gets only jobs' runs that built an environment visible to viewers.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "job_id": JOB_ID,
        "status": {
            "type": "string",
            "enum": ["queued", "running", "success", "failed", "error", "cancelled", "blocked"],
        },
        "pull_request": {"type": "integer", "description": "A pull request's number."},
        "before": {"type": "integer", "description": "Only runs older than this run, by its number."},
        "limit": LIMIT,
    },
    read_only=True,
    untrusted=("runs[].job",),
    viewers=_runs_for_viewers,
)
def list_runs(call: Call) -> dict[str, Any]:
    return _list_runs(call, "", _run_summary)


def _list_runs(
    call: Call, only: str, summary: Callable[[Call, dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """A page of runs, narrowed by `only`, a condition in SQL, each as `summary` gives it."""
    project = _project(call, call.text("project"))
    limit = _limit(call)
    status = call.text("status")
    if status and status not in ("queued", "running", *runs.FINISHED):
        raise ToolError(
            "invalid", "status should be queued, running, success, failed, error, cancelled or blocked."
        )
    where = (
        " where e.project_id = %(p)s and (%(env)s::text is null or e.slug = %(env)s)"
        " and (e.active or e.slug = %(env)s or r.job_id = %(job)s)"
        " and (%(job)s::bigint is null or r.job_id = %(job)s) and (%(status)s::text is null or r.status::text = %(status)s)"
        " and (%(pr)s::int is null or r.pr_number = %(pr)s)" + only
    )
    params = {
        "p": project["id"],
        "slug": project["slug"],
        "env": call.text("environment"),
        "job": call.number("job_id"),
        "status": status,
        "pr": call.number("pull_request"),
        "before": call.number("before"),
        "limit": limit,
    }
    base = (
        " from runs r join environments e on e.id = r.environment_id left join jobs j on j.id = r.job_id"
        + where
    )
    rows = call.conn.execute(
        "select r.*, r.status::text as status, e.slug as environment_slug, j.name as job_name,"
        " %(slug)s as project_slug"
        + base
        + " and (%(before)s::bigint is null or r.number < %(before)s) order by r.id desc limit %(limit)s",
        params,
    ).fetchall()
    total = call.conn.execute("select count(*) as n" + base, params).fetchone()
    return {
        "runs": [summary(call, r) for r in rows],
        "total": total["n"] if total else 0,
        "next": rows[-1]["number"] if len(rows) == limit else None,
    }


def _steps(call: Call, run_id: int) -> list[dict[str, Any]]:
    return [
        {
            "position": s["position"],
            "command": _shown_step(steps.run_line(s["kind"], s["args"])),
            "status": s["status"],
            "from_run": s["from_run"],
            "exit_code": s["exit_code"],
            "started_at": s["started_at"],
            "finished_at": s["finished_at"],
        }
        for s in call.conn.execute(
            "select position, kind, args, status::text as status, exit_code, started_at, finished_at,"
            " (select number from runs where id = from_run_id) as from_run from run_steps where run_id = %s order by position",
            (run_id,),
        )
    ]


def _fingerprint(call: Call, run_id: int) -> tuple:
    """What changes as a run moves along: its status and each step's."""
    with call.pool.connection() as conn:
        rows = conn.execute(
            "select r.status::text as status, r.cancel_requested, r.project_id,"
            " array(select status::text from run_steps where run_id = r.id order by position) as steps"
            " from runs r where r.id = %s",
            (run_id,),
        ).fetchone()
    if rows is None or not call.identity.sees(rows["project_id"]):
        return ()
    return (rows["status"], rows["cancel_requested"], tuple(rows["steps"]))


def _wait_for_run(call: Call, number: int, run_id: int) -> dict[str, Any]:
    """The run, once its status or a step's changes, or after wait_seconds."""
    wait = call.number("wait_seconds", 0, 0, 30) or 0
    if wait:
        # Polls with a short connection each time, so a waiting agent doesn't hold one for half a minute.
        start = _fingerprint(call, run_id)
        if not start:
            raise ToolError("not_found", f"There's no run {number}.")
        call.release()  # Not held while it waits.
        deadline = time.monotonic() + wait
        while start[0] not in runs.FINISHED and time.monotonic() < deadline:
            time.sleep(1)
            if _fingerprint(call, run_id) != start:
                break
    return _run(call, number)


def _run_summary_for_viewers(call: Call) -> dict[str, Any]:
    number = call.required_number("run")
    run = _run(call, number)
    if not health.can_see_run(call.conn, run["id"]):
        # As if it isn't there, in the same words.
        raise ToolError("not_found", f"{run['project_name']} has no run {number}. list_runs shows them.")
    run = _wait_for_run(call, number, run["id"])
    built = health.run_summary(call.conn, run["id"])
    return _run_for_viewers(call, run) | {
        "finished": run["status"] in runs.FINISHED,
        "project": run["project_slug"],
        "landed": _landed(call, run["id"]),
        "built": built["built"],
        "tests": {
            "passed": built["tests_passed"],
            "warned": built["tests_warned"],
            "failed": built["tests_failed"],
        },
    }


@tool(
    "get_run",
    "read",
    "Get a Run",
    "A run's status, trigger, git ref and commit, dbt and DuckDB versions, timings and each step's status; a running"
    " run reports its current step, and a run that built what landed says which flights, how it chose what to"
    " build, the sources and the tables that got no rows. With wait_seconds (up to 30), it waits for the run's status or a step's to change"
    " before answering, so a run can be followed without polling in a tight loop. A viewer's token gets a summary:"
    " its status, timings, what landed, the models it built and its tests counted.",
    {
        "project": PROJECT,
        "run": RUN,
        "wait_seconds": {"type": "integer", "description": "0 to 30. Default 0."},
    },
    ("run",),
    read_only=True,
    untrusted=("error", "job"),
    viewers=_run_summary_for_viewers,
)
def get_run(call: Call) -> dict[str, Any]:
    number = call.required_number("run")
    run_id = _run(call, number)["id"]
    run = _wait_for_run(call, number, run_id)
    steps = _steps(call, run_id)
    current = next((s for s in steps if s["status"] == "running"), None)
    return {
        "number": run["number"],
        "status": run["status"],
        "finished": run["status"] in runs.FINISHED,
        "job": run["job_name"],
        "job_id": run["job_id"],
        "environment": run["environment_slug"],
        "project": run["project_slug"],
        "trigger": run["trigger"],
        "triggered_by": run["triggered_by_name"],
        "pull_request": run["pr_number"],
        "git_ref": run["git_ref"],
        "git_sha": run["git_sha"],
        "dbt_version": run["dbt_version"],
        "duckdb_version": run["duckdb_version"],
        "queued_at": run["queued_at"],
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "error": run["error"],
        "cancel_requested": run["cancel_requested"],
        "current_step": current["position"] if current else None,
        "steps": steps,
        "landed": _landed(call, run_id),
        "url": _run_url(call, run["project_slug"], run["number"]),
    }


def _landed(call: Call, run_id: int) -> dict[str, Any] | None:
    """What landed for a run, and how it chose what to build from it."""
    landed = landings.for_run(call.conn, run_id)
    if landed is None:
        return None
    return {
        "flights": [{"name": f["name"], "runs": [r["number"] for r in f["runs"]]} for f in landed["flights"]],
        "scope": landed["scope"],
        "sources": landed["sources"],
        "other_sources": landed["other"],
        "no_rows": landed["empty"],
    }


@tool(
    "get_run_log",
    "read",
    "Get a Run's Log",
    "A run's log as plain text lines, in pages: from a line number onward (after), or the last lines (tail)."
    " Secrets are masked before the log is stored.",
    {
        "project": PROJECT,
        "run": RUN,
        "after": {"type": "integer", "description": "Only lines after this line number."},
        "tail": {"type": "integer", "description": "Only the last this many lines, up to 2000."},
        "limit": {"type": "integer", "description": "Lines per page, 1 to 2000. Default 500."},
    },
    ("run",),
    read_only=True,
    untrusted=("lines[].text",),
)
def get_run_log(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    limit = call.number("limit", 500, 1, 2000) or 500
    tail = call.number("tail", None, 1, 2000)
    after = call.number("after", 0) or 0
    total = call.conn.execute(
        "select count(*) as n, max(seq) as last from run_logs where run_id = %s", (run["id"],)
    ).fetchone()
    if tail:
        rows = list(
            reversed(
                call.conn.execute(
                    "select seq, line from run_logs where run_id = %s order by seq desc limit %s",
                    (run["id"], tail),
                ).fetchall()
            )
        )
    else:
        rows = call.conn.execute(
            "select seq, line from run_logs where run_id = %s and seq > %s order by seq limit %s",
            (run["id"], after, limit),
        ).fetchall()
    last = rows[-1]["seq"] if rows else after
    return {
        "run": run["number"],
        "status": run["status"],
        "finished": run["status"] in runs.FINISHED,
        "lines": [{"number": r["seq"], "text": ansi.strip(r["line"])} for r in rows],
        "total_lines": total["n"] if total else 0,
        # Pass as `after` for the next page; while the run goes on, more lines keep arriving after it.
        "next": last if total and total["last"] and last < total["last"] else None,
    }


def _node(n: dict[str, Any], step_commands: dict[int, str]) -> dict[str, Any]:
    view = results.detail_view(n)
    detail = view["d"]
    return {
        "name": results.short_name(n["unique_id"]),
        "unique_id": n["unique_id"],
        "type": n["resource_type"],
        "status": n["status"],
        "step": step_commands.get(n["step"]),
        "finding": view["explanation"],
        "message": (n["message"] or "").strip() or None,
        "failures": n["failures"],
        "checks": view["check"],
        "severity": view["severity"],
        "file": detail.get("path") or detail.get("original_file_path"),
        "sql": detail.get("sql"),
        "depends_on": view["depends_on"],
        "seconds": n["execution_time"],
    }


@tool(
    "get_run_results",
    "read",
    "Get a Run's Results",
    "A run's results grouped as on its page: failures and warnings in full, each with dbt's message, the test's"
    " finding in plain words, its SQL and the file it's defined in; passing and skipped results as counts by type."
    " With name, that one result in full, whatever its outcome.",
    {
        "project": PROJECT,
        "run": RUN,
        "name": {"type": "string", "description": "A result's name or unique id, e.g. orders."},
    },
    ("run",),
    read_only=True,
    untrusted=("needs_attention[].message", "needs_attention[].sql", "result.message", "result.sql"),
)
def get_run_results(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    nodes = call.conn.execute(
        "select step, unique_id, resource_type, status, execution_time, message, failures, detail from run_nodes"
        " where run_id = %s order by step, unique_id",
        (run["id"],),
    ).fetchall()
    commands = {s["position"]: s["command"] for s in _steps(call, run["id"])}
    name = call.text("name")
    if name:
        match = [n for n in nodes if name in (n["unique_id"], results.short_name(n["unique_id"]))]
        if not match:
            raise ToolError("not_found", f"Run {run['id']} has no result named {name}.")
        return {"run": run["number"], "result": _node(match[-1], commands)}
    buckets = results.group(nodes, commands)
    attention = [row for b in buckets if b.key in results.ATTENTION for row in b.rows]
    return {
        "run": run["number"],
        "status": run["status"],
        "summary": {b.label.lower(): {t.label: t.count for t in b.types} for b in buckets},
        "needs_attention": [_node(n, commands) for n in attention],
        "total": len(nodes),
    }


# An artifact's content is returned whole only below this, leaving room in the response for the rest.
MAX_ARTIFACT_BYTES = 200 * 1024


@tool(
    "get_run_artifacts",
    "read",
    "Get a Run's Artifacts",
    "The files a run kept: the manifest, run results, semantic manifest, catalog and v2's Parquet metadata, each"
    " with its size. With node, a query over the manifest for one model, source, seed, snapshot, test, macro or"
    " metric: its file, code as written and compiled, relation, columns, what it depends on, what uses it and its"
    " tests. With artifact, one JSON artifact's content, up to 200 KB; a larger one is downloaded from the run's"
    " page, or asked about by node.",
    {
        "project": PROJECT,
        "run": RUN,
        "node": {
            "type": "string",
            "description": "A name or unique id, e.g. orders, model.analytics.orders or raw.orders for a source.",
        },
        "artifact": {
            "type": "string",
            "description": "A path from the list, e.g. run_results.json or steps/2/run_results.json.",
        },
    },
    ("run",),
    read_only=True,
    untrusted=("node", "content"),
)
def get_run_artifacts(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    root = call.settings.artifacts_dir
    files = run_artifacts.listing(root, run["id"])
    out: dict[str, Any] = {
        "run": run["number"],
        "status": run["status"],
        "artifacts": [
            f | {"url": _run_url(call, run["project_slug"], run["number"]) + f"/artifacts/{f['path']}"}
            for f in files
        ],
        "url": _run_url(call, run["project_slug"], run["number"]),
    }
    node, artifact = call.text("node"), call.text("artifact")
    if node and artifact:
        raise ToolError("invalid", "Ask for a node or an artifact, not both.")
    if not files and (node or artifact):
        raise ToolError("not_found", f"Run {run['id']} kept no artifacts.")
    if node:
        manifest = run_artifacts.resolve(root, run["id"], "manifest.json")
        if manifest is None:
            raise ToolError("not_found", f"Run {run['id']} kept no manifest.")
        data = run_artifacts.load_json(manifest)
        found = run_artifacts.find(data, node)
        if not found:
            raise ToolError("not_found", f"Run {run['id']}'s manifest has nothing named {node}.")
        out["node"] = run_artifacts.describe(data, found[0])
        out["other_matches"] = [e["unique_id"] for e in found[1:]]
    elif artifact:
        path = run_artifacts.resolve(root, run["id"], artifact)
        if path is None:
            raise ToolError(
                "not_found", f"Run {run['id']} kept no {artifact}. Leave artifact out to list them."
            )
        if path.suffix != ".json":
            raise ToolError("invalid", f"{artifact} isn't JSON; download it from {out['url']}.")
        size = path.stat().st_size
        if size > MAX_ARTIFACT_BYTES:
            raise ToolError(
                "too_large",
                f"{artifact} is {size // 1024} KB, over the {MAX_ARTIFACT_BYTES // 1024} KB cap. Ask about one"
                f" node with node, or download it from {out['url']}.",
            )
        out["artifact"] = artifact
        out["content"] = run_artifacts.load_json(path)
    return out


@tool(
    "get_ci_report",
    "read",
    "Get a Pull Request's CI Report",
    "For a pull request: each CI job's latest run, with the result its check run and comment show and the failing"
    " nodes with dbt's messages.",
    {
        "project": PROJECT,
        "pull_request": {"type": "integer", "description": "The pull request's number.", "examples": [128]},
    },
    ("pull_request",),
    read_only=True,
    untrusted=("title", "jobs[].summary", "jobs[].failing"),
)
def get_ci_report(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    number = call.required_number("pull_request")
    pr = call.conn.execute(
        "select number, title, head_sha, url from pull_requests where project_id = %s and number = %s",
        (project["id"], number),
    ).fetchone()
    if pr is None:
        raise ToolError("not_found", f"{project['name']} has no CI runs for pull request #{number}.")
    latest = call.conn.execute(
        "select distinct on (r.job_id) r.id, r.number, r.status::text as status, r.pr_number, r.pr_sha, r.error,"
        " r.schema_override, r.database_override, r.flights_report, j.name as job_name,"
        " (select slug from projects where id = r.project_id) as project_slug"
        " from runs r join jobs j on j.id = r.job_id where r.project_id = %s and r.pr_number = %s and r.kind = 'job'"
        " order by r.job_id, r.id desc",
        (project["id"], number),
    ).fetchall()
    jobs = []
    for run in sorted(latest, key=lambda r: r["job_name"]):
        title, summary, text = ci.summarize(call.conn, call.settings.base_url, run)
        jobs.append(
            {
                "job": run["job_name"],
                "run": run["number"],
                "status": run["status"],
                "result": title,
                "summary": summary,
                "failing": text or None,
                # The diff's details hold rows of the data, which viewers don't see; its line is for operators too.
                "data_diff": (
                    diffs.headline(diff)
                    if call.identity.allows("operate") and (diff := diffs.load(call.conn, run["id"]))
                    else None
                ),
                "url": _run_url(call, run["project_slug"], run["number"]),
            }
        )
    return {
        "pull_request": number,
        "title": pr["title"],
        "head_sha": pr["head_sha"],
        "url": pr["url"],
        "jobs": jobs,
    }


def _diff_model(m: dict[str, Any], full: bool) -> dict[str, Any]:
    out = {
        "model": m["name"],
        "unique_id": m["unique_id"],
        "raw_table": m["raw"],
        "change": m["change"],
        "differs": m["differs"],
        "relation": m["head_relation"],
        "compared_with": m["base_relation"],
        "primary_key": m["primary_key"],
        "rows": {"before": m["base_rows"], "after": m["head_rows"]},
        "added_rows": m["added_rows"],
        "removed_rows": m["removed_rows"],
        "changed_rows": m["changed_rows"],
        "column_changes": m["column_changes"],
        "note": m["note"],
    }
    if full:
        out["key_source"] = m["key_source"]
        out["matched_rows"] = m["matched_rows"]
        out["columns"] = m["columns"]
        out["samples"] = m["samples"]
    return out


@tool(
    "get_data_diff",
    "operate",
    "Get a Pull Request Run's Data Diff",
    "What a pull request's CI run changed in the data: each model it built, compared with the same model in the"
    " run it deferred to. The summary comes first, then the models, those that changed first, with row counts on"
    " each side and rows added, removed and changed. With model, that one in full: rows changed per column and"
    " sample rows. The diff holds rows of the data, so it needs the operate scope. Pass the returned `next` as"
    " `offset` for the page after.",
    {
        "project": PROJECT,
        "run": RUN,
        "model": {"type": "string", "description": "A model's name or unique id, e.g. orders."},
        "offset": {"type": "integer", "description": "Skip this many models. Default 0."},
        "limit": LIMIT,
    },
    ("run",),
    read_only=True,
    untrusted=("model.samples", "model.note", "models[].note"),
)
def get_data_diff(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    diff = diffs.load(call.conn, run["id"])
    if diff is None:
        if run["pr_number"] is None:
            raise ToolError("not_found", f"Run {run['id']} isn't a pull request run, so it has no data diff.")
        raise ToolError(
            "not_found", f"Run {run['id']} has no data diff yet. It's made when the run finishes."
        )
    name = call.text("model")
    if name:
        match = [m for m in diff["models"] if name in (m["unique_id"], m["name"])]
        if not match:
            raise ToolError("not_found", f"Run {run['id']}'s data diff has no model named {name}.")
        return {"run": run["number"], "model": _diff_model(match[0], full=True)}
    limit, offset = _limit(call), call.number("offset", 0) or 0
    page = diff["models"][offset : offset + limit]
    return {
        "run": run["number"],
        "pull_request": run["pr_number"],
        "status": diff["status"],
        "summary": diffs.headline(diff),
        "compared_with_run": diff["base_run_number"],
        "counts": diff["counts"],
        "models": [_diff_model(m, full=False) for m in page],
        "total": len(diff["models"]),
        "next": offset + limit if offset + limit < len(diff["models"]) else None,
        "saved_to": diff["saved_to"],
        "saved_tables": diff["saved_tables"],
        "url": _run_url(call, run["project_slug"], run["number"]) + "#data-diff",
    }


@tool(
    "query_data_diff",
    "operate",
    "Query a Saved Data Diff's Rows",
    "Every row a pull request run's data diff found for one model, a page at a time, read from the tables its save"
    " wrote to MotherDuck: rows added, removed, or (with a key) changed, each changed column as <column>__before and"
    " <column>__after. Save the diff with save_data_diff first. The rows are fixed when it's saved, and stay this"
    " run's until another save replaces them or the pull request closes. Up to 500 rows a page; pass the returned"
    " `next` as `offset` for the page after. The rows are the data itself, so it needs the operate scope.",
    {
        "project": PROJECT,
        "run": RUN,
        "model": {
            "type": "string",
            "description": "A model's name or unique id, e.g. orders.",
            "examples": ["orders"],
        },
        "kind": {
            "type": "string",
            "enum": list(diff_queries.KINDS),
            "description": "added, removed or changed.",
            "examples": ["changed"],
        },
        "offset": {"type": "integer", "description": "Skip this many rows. Default 0."},
        "limit": {"type": "integer", "description": "Rows per page, 1 to 500. Default 100."},
    },
    ("run", "model", "kind"),
    read_only=True,
    open_world=True,
    untrusted=("columns", "rows"),
)
def query_data_diff(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    kind = call.text("kind")
    if kind not in diff_queries.KINDS:
        raise ToolError("invalid", f"kind should be one of {', '.join(diff_queries.KINDS)}.")
    offset = call.number("offset", 0) or 0
    limit = call.number("limit", 100, 1, 500) or 100
    try:
        relation, model = diff_queries.saved_table(call.conn, run["id"], call.text("model") or "", kind)
    except diff_queries.Unavailable as e:
        raise ToolError("not_found", str(e)) from None
    try:
        answer = diff_queries.request(
            call.pool.connection, run["id"], run["environment_id"], relation, offset, limit
        )
    except TimeoutError:
        raise ToolError(
            "timeout", f"The worker didn't answer in {diff_queries.WAIT_SECONDS}s. Is it running? Try again."
        ) from None
    if answer["status"] == "failed":
        raise ToolError("unavailable", answer["error"] or "The worker couldn't read the rows.")
    rows = answer["rows"] or []
    total = answer["total"] or 0
    return {
        "run": run["number"],
        "model": model["name"],
        "kind": kind,
        "table": ".".join(relation),
        "key": model["primary_key"],
        "columns": answer["columns"] or [],
        "rows": rows,
        "total": total,
        "offset": offset,
        "next": offset + len(rows) if offset + len(rows) < total else None,
        "url": _run_url(call, run["project_slug"], run["number"]) + "#data-diff",
    }


# Operating


@tool(
    "run_job",
    "operate",
    "Run a Job",
    "Queue a run of a job as it's defined. It waits in its environment's queue like any other run, and writes to"
    " MotherDuck as the environment's MotherDuck account. Returns the run's number; follow it with get_run.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=False,
    open_world=True,
)
def run_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    try:
        run_id = operations.start_job(call.conn, job["id"], call.actor_id, call.via)
    except operations.CantStart as e:
        raise ToolError("conflict", str(e)) from None
    return {**_queued(call, run_id), "status": "queued", "job": job["name"]}


@tool(
    "run_command",
    "operate",
    "Run a Command",
    "Queue one dbt command (e.g. `dbt build --select my_model+`), or flights by name (e.g. `flight orders+`), to run"
    " once in an environment without a job. A + after a flight builds everything downstream of what it loaded once the"
    " flights have run; without one, the flights only run. A dbt command builds what the environment follows, waits in"
    " its queue like any other run and writes to MotherDuck as the environment's MotherDuck account. {{app}} sets the"
    " project, profile and target, and --state and --defer to the environment's last build when the command compares"
    " with it, as state:modified does. Returns the run's number; follow it with get_run.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "command": {
            "type": "string",
            "description": "A dbt command, or `flight` and the names of flights from list_flights.",
            "examples": ["dbt build --select my_model+", "flight orders+"],
        },
    },
    ("environment", "command"),
    read_only=False,
    open_world=True,
)
def run_command(call: Call) -> dict[str, Any]:
    env = _environment(call)
    try:
        run_id = operations.run_command(
            call.conn, env["id"], call.text("command") or "", call.actor_id, call.via
        )
    except operations.CantRunCommand as e:
        raise ToolError("invalid", str(e)) from None
    return {
        **_queued(call, run_id),
        "status": "queued",
        "command": steps.typed(call.text("command") or ""),
    }


@tool(
    "cancel_run",
    "operate",
    "Cancel a Run",
    "Cancel a queued run, or stop a running one. A finished run is left as it is.",
    {"project": PROJECT, "run": RUN},
    ("run",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def cancel_run(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    outcome = operations.cancel_run(call.conn, run["id"], call.actor_id, call.via)
    return {
        "run": run["number"],
        "result": {"cancelled": "Cancelled before it started.", "running": "Asked to stop."}.get(
            outcome or "", f"Nothing to do: it had already finished ({run['status']})."
        ),
    }


@tool(
    "rerun_run",
    "operate",
    "Rerun a Run",
    "Run a finished run again, with its job's steps as they are now. One that didn't succeed picks up at the step"
    " it stopped at, without running the ones before it, or flights that succeeded in it, again; run_job runs them all. A pull request's run builds the pull request's"
    " newest commit and reports to it, so CI can be tried again without a push; only the latest run of each job or"
    " check for an open pull request can be rerun, and it always runs in full. A run_command run runs its command again. Any other run builds"
    " what its environment follows, as run_job does. It waits in the environment's queue. Returns the new run's number; follow it with get_run.",
    {"project": PROJECT, "run": RUN},
    ("run",),
    read_only=False,
    open_world=True,
)
def rerun_run(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    try:
        new_id = operations.rerun(call.conn, run["id"], call.actor_id, call.via)
    except operations.CantRerun as e:
        raise ToolError("invalid", str(e)) from None
    return {**_queued(call, new_id), "status": "queued", "rerun_of": run["number"]}


@tool(
    "save_data_diff",
    "operate",
    "Save a Data Diff to MotherDuck",
    "Write a pull request run's data diff to MotherDuck to dig into there: for each model that changed, a table of"
    " every row added, every row removed and, with a key, every changed row with each column before and after."
    " The tables go beside the pull request's build, in its database's duckbuild_diff schema or a"
    " ci_pr_<number>_diff schema, and its cleanup drops them. Only the latest run of a job for an open pull request"
    " can be saved. It waits in the environment's queue; follow it with get_run. A save already waiting is"
    " returned rather than queued again. Once it's done, query_data_diff pages through the rows.",
    {"project": PROJECT, "run": RUN},
    ("run",),
    read_only=False,
    idempotent=True,
    open_world=True,
)
def save_data_diff(call: Call) -> dict[str, Any]:
    run = _run(call, call.required_number("run"))
    try:
        save_run = operations.save_diff(call.conn, run["id"], call.actor_id, call.via)
    except operations.CantSave as e:
        raise ToolError("invalid", str(e)) from None
    saved = _queued(call, save_run)
    return {"run": run["number"], "save_run": saved["run"], "url": saved["url"]}


def _toggle(call: Call, done: bool, now: str, already: str) -> dict[str, Any]:
    return {"result": now if done else already}


@tool(
    "pause_job",
    "operate",
    "Pause a Job",
    "Stop a job from starting new runs, from any trigger: schedules, git and pull requests. Runs already queued or"
    " running carry on.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def pause_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    done = operations.set_job_enabled(call.conn, job, False, call.actor_id, call.via)
    return {
        "job_id": job["id"],
        **_toggle(call, done, f"{job['name']} is paused.", f"{job['name']} was already paused."),
    }


@tool(
    "resume_job",
    "operate",
    "Resume a Job",
    "Let a paused job start runs again.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def resume_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    done = operations.set_job_enabled(call.conn, job, True, call.actor_id, call.via)
    return {
        "job_id": job["id"],
        **_toggle(call, done, f"{job['name']} runs again.", f"{job['name']} wasn't paused."),
    }


@tool(
    "pause_schedules",
    "operate",
    "Pause a Job's Schedules",
    "Pause all of a job's schedules at once, keeping each one. Runs from git, pull requests and by hand still start.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def pause_schedules(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    done = operations.set_schedules_paused(call.conn, job, True, call.actor_id, call.via)
    return {
        "job_id": job["id"],
        **_toggle(call, done, "Its schedules are paused.", "They were already paused."),
    }


@tool(
    "resume_schedules",
    "operate",
    "Resume a Job's Schedules",
    "Resume a job's paused schedules. Each starts from its next time after now, not the times it missed.",
    {"job_id": JOB_ID},
    ("job_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def resume_schedules(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    done = operations.set_schedules_paused(call.conn, job, False, call.actor_id, call.via)
    return {"job_id": job["id"], **_toggle(call, done, "Its schedules run again.", "They weren't paused.")}


def _schedule(call: Call) -> tuple[dict[str, Any], dict[str, Any]]:
    schedule_id = call.required_number("schedule_id")
    s = call.conn.execute("select * from job_schedules where id = %s", (schedule_id,)).fetchone()
    if s is None:
        raise ToolError("not_found", f"There's no schedule {schedule_id}. get_job lists a job's schedules.")
    return s, _job(call, s["job_id"])


SCHEDULE_ID = {"type": "integer", "description": "The schedule's id, from get_job.", "examples": [7]}


@tool(
    "pause_schedule",
    "operate",
    "Pause One Schedule",
    "Pause one of a job's schedules.",
    {"schedule_id": SCHEDULE_ID},
    ("schedule_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def pause_schedule(call: Call) -> dict[str, Any]:
    s, job = _schedule(call)
    done = operations.set_schedule_paused(call.conn, s, job, True, call.actor_id, call.via)
    return {"schedule_id": s["id"], **_toggle(call, done, "Paused.", "It was already paused.")}


@tool(
    "resume_schedule",
    "operate",
    "Resume One Schedule",
    "Resume one of a job's schedules, from its next time after now.",
    {"schedule_id": SCHEDULE_ID},
    ("schedule_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def resume_schedule(call: Call) -> dict[str, Any]:
    s, job = _schedule(call)
    done = operations.set_schedule_paused(call.conn, s, job, False, call.actor_id, call.via)
    return {"schedule_id": s["id"], **_toggle(call, done, "Runs again.", "It wasn't paused.")}


# Changing jobs and environments (admin)

JOB_PROPERTIES = {
    "name": {"type": "string", "description": "Up to 80 characters.", "examples": ["Nightly Build"]},
    "steps": {
        "type": "array",
        "items": {"type": "string"},
        "description": 'Steps in order: dbt commands, as typed after `dbt`, and "deploy flights", "run flights",'
        ' "publish guides" and "publish dives". "run flights" runs every flight of the environment side by side and'
        " waits for them; --changed runs those whose deployed version hasn't run successfully yet, and --only orders"
        " customers chosen ones. --at-once 3 limits how many run together, and --if-one-fails is build (go on with"
        " what landed, then end as failed) or stop, the default with --changed. A CI job takes only dbt commands and"
        ' "run flights --changed", which runs the flights the pull request changes.',
        "examples": [
            ["seed", "build --select tag:daily"],
            ["deploy flights", "run flights --changed", "build --select state:modified+"],
            ["run flights --only orders customers", "build"],
        ],
    },
    "enabled": {"type": "boolean"},
    "on_pull_request": {
        "type": "boolean",
        "description": "Run on pull requests (CI), in an environment that follows a branch. A job starts one way: on_pull_request and"
        " on_merges_and_releases can't both be set, and a job with either has no schedules.",
    },
    "pull_request_builds_into": {"type": "string", "enum": ["database", "schema"]},
    "diff_sample_rows": {
        "type": "integer",
        "description": "How many rows added, removed and changed a pull request's data diff keeps per model, 0 to 100.",
    },
    "diff_skip_time_columns": {
        "type": "boolean",
        "description": "Leave columns that change with time alone out of a pull request's data diff: counts of"
        " days since or until a date, and metadata timestamps such as synced_at. Default true.",
    },
    "landed_only": {
        "type": "boolean",
        "description": "For a scheduled job whose environment reads raw data: each scheduled run builds"
        " only the dbt sources that flights loaded since the job's last successful run, and what's downstream."
        " Runs started by hand build everything. Default true for a job that runs flights, else false.",
    },
    "other_sources": {
        "type": "boolean",
        "description": "With landed_only: also build every source that doesn't come from flights. Default true.",
    },
    "on_merges_and_releases": {
        "type": "boolean",
        "description": "Run on merges and releases: a merge to the branch the environment follows, a push of its tag, or a published release.",
    },
}
SCHEDULE_ITEM = {
    "type": "object",
    "properties": {
        "cron": {"type": "string", "description": "A five-field cron expression, e.g. 0 6 * * 1-5."},
        "timezone": {"type": "string", "description": "An IANA zone, e.g. Europe/Paris. Default UTC."},
    },
    "required": ["cron"],
}


def _job_form(call: Call, current: dict[str, Any], environment_id: int) -> FormData:
    """The job form, as the UI would post it: current values with the call's changes on top."""
    get = call.args.get
    lines = get("steps", steps.lines(current.get("steps") or []))
    if not isinstance(lines, list) or not all(isinstance(s, str) for s in lines):
        raise ToolError("invalid", "steps should be a list of text.")
    pairs: list[tuple[str, str | UploadFile]] = [
        ("environment_id", str(environment_id)),
        ("name", str(get("name", current.get("name", "")))),
        ("pr_isolation", str(get("pull_request_builds_into", current.get("pr_isolation", "database")))),
        ("diff_samples", str(get("diff_sample_rows", current.get("diff_samples", 20)))),
        *[("steps", s) for s in lines],
    ]
    if get("diff_skip_time_columns", current.get("diff_skip_time_columns", True)):
        pairs.append(("diff_skip_time_columns", "on"))
    # A scheduled job that runs flights builds what they loaded, unless it says otherwise.
    runs_flights = not current and any(steps.kind_of(s) == steps.RUN_FLIGHTS for s in lines)
    for key, column in (
        ("enabled", "enabled"),
        ("on_pull_request", "on_pull_request"),
        ("on_merges_and_releases", "on_merges_and_releases"),
        ("landed_only", "landed_only"),
        ("other_sources", "other_sources"),
    ):
        default = key in ("enabled", "other_sources") or (key == "landed_only" and runs_flights)
        if get(key, current.get(column, default)):
            pairs.append((column, "on"))
    return FormData(pairs)


def _form_errors(errs: dict[str, Any]) -> ToolError:
    parts = []
    for key, message in errs.items():
        if key == "step_errors":
            parts += [f"step {i + 1}: {m}" for i, m in sorted(message.items())]
        else:
            parts.append(f"{key.replace('_', ' ')}: {message}")
    return ToolError("invalid", "; ".join(parts))


def _schedule_items(call: Call, key: str) -> list[dict[str, Any]]:
    items = call.args.get(key) or []
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ToolError("invalid", f"{key} should be a list of objects.")
    return items


@tool(
    "create_job",
    "admin",
    "Create a Job",
    "Add a job to an environment: its steps, triggers and schedules. Returns the new job.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        **JOB_PROPERTIES,
        "schedules": {"type": "array", "items": SCHEDULE_ITEM, "description": "Schedules to add."},
    },
    ("environment", "name", "steps"),
    read_only=False,
    destructive=True,
)
def create_job(call: Call) -> dict[str, Any]:
    env = _environment(call)
    form = _job_form(call, {}, env["id"])
    values, errs = validate_job(form, env["id"])
    check_job(call.conn, env["project_id"], values, errs)
    if errs:
        raise _form_errors(errs)
    try:
        with call.conn.transaction():
            job_id = operations.create_job(
                call.conn, kept(values), None, call.actor_id, call.via, env["slug"]
            )
            for item in _schedule_items(call, "schedules"):
                operations.add_schedule(
                    call.conn,
                    job_id,
                    str(item.get("cron", "")),
                    str(item.get("timezone") or "UTC"),
                    call.actor_id,
                    call.via,
                )
    except errors.UniqueViolation:
        raise ToolError("conflict", f"{env['name']} already has a job named {values['name']}.") from None
    except ScheduleError as e:
        raise ToolError("invalid", f"schedules: {e}") from None
    call.args = {"job_id": job_id}
    return {"changed": ["Created."], **get_job(call)}


@tool(
    "update_job",
    "admin",
    "Change a Job",
    "Change a job's name, steps, triggers, or which environment it's in (in the same project),"
    " and add, change or remove its schedules. Only what's given changes. Returns what changed.",
    {
        "job_id": JOB_ID,
        "environment": {"type": "string", "description": "Move it to this environment of its project."},
        **JOB_PROPERTIES,
        "add_schedules": {"type": "array", "items": SCHEDULE_ITEM},
        "update_schedules": {
            "type": "array",
            "items": {
                **SCHEDULE_ITEM,
                "properties": {**SCHEDULE_ITEM["properties"], "id": SCHEDULE_ID},
                "required": ["id", "cron"],
            },
        },
        "remove_schedules": {"type": "array", "items": {"type": "integer"}, "description": "Schedule ids."},
    },
    ("job_id",),
    read_only=False,
    destructive=True,
)
def update_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    environment_id = job["environment_id"]
    if call.text("environment"):
        row = call.conn.execute(
            "select id from environments where project_id = %s and slug = %s",
            (job["project_id"], call.text("environment")),
        ).fetchone()
        if row is None:
            raise ToolError(
                "invalid", f"environment: there's no environment {call.text('environment')} in this project."
            )
        environment_id = row["id"]
    values, errs = validate_job(_job_form(call, job, environment_id), job["environment_id"])
    check_job(call.conn, job["project_id"], values, errs, job)
    check_schedules_allowed(call.conn, job["id"], values, errs, call.args.get("remove_schedules"))
    if errs:
        raise _form_errors(errs)
    changes: list[str] = []
    try:
        with call.conn.transaction():
            changed = operations.update_job(call.conn, job, kept(values), call.actor_id, call.via)
            changes += [f"{k.replace('_', ' ')}: {v['from']} → {v['to']}" for k, v in changed.items()]
            for item in _schedule_items(call, "add_schedules"):
                s = operations.add_schedule(
                    call.conn,
                    job["id"],
                    str(item.get("cron", "")),
                    str(item.get("timezone") or "UTC"),
                    call.actor_id,
                    call.via,
                )
                changes.append(f"added schedule {s['id']}: {s['cron']} {s['timezone']}")
            fresh = _job(call, job["id"])
            for item in _schedule_items(call, "update_schedules"):
                s = call.conn.execute(
                    "select * from job_schedules where id = %s and job_id = %s", (item.get("id"), job["id"])
                ).fetchone()
                if s is None:
                    raise ToolError("not_found", f"The job has no schedule {item.get('id')}.")
                operations.update_schedule(
                    call.conn,
                    s,
                    fresh,
                    str(item.get("cron", "")),
                    str(item.get("timezone") or s["timezone"]),
                    call.actor_id,
                    call.via,
                )
                changes.append(f"changed schedule {s['id']}")
            for schedule_id in call.args.get("remove_schedules") or []:
                s = call.conn.execute(
                    "select * from job_schedules where id = %s and job_id = %s", (schedule_id, job["id"])
                ).fetchone()
                if s is None:
                    raise ToolError("not_found", f"The job has no schedule {schedule_id}.")
                operations.delete_schedule(call.conn, s, call.actor_id, call.via)
                changes.append(f"removed schedule {schedule_id}")
    except errors.UniqueViolation:
        raise ToolError("conflict", f"That environment already has a job named {values['name']}.") from None
    except ScheduleError as e:
        raise ToolError("invalid", f"schedules: {e}") from None
    call.args = {"job_id": job["id"]}
    return {"changed": changes or ["Nothing: it already was that way."], **get_job(call)}


SOURCE_DATABASES = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "source": {
                "type": ["string", "null"],
                "description": "An environment's raw data, as project/environment or just environment in this project;"
                f' "{local.RUN_HISTORY}" for the project\'s run history; md:<database> or a share URL; a local .duckdb'
                " file (local targets only).",
            },
            "alias": {
                "type": ["string", "null"],
                "description": "The name dbt sources use. Raw data has its own, and run history is"
                " duckbuild.",
            },
        },
    },
}


ENVIRONMENT_CHANGES = {
    "follows": {"type": "string", "enum": ["release", "prerelease", "branch", "tag"]},
    "ref_name": {"type": "string", "description": "The branch or tag, when it follows one."},
    "database": {
        "type": ["string", "null"],
        "description": "The target database, where dbt builds; null if it runs no dbt.",
    },
    "raw_database": {
        "type": ["string", "null"],
        "description": "Where its flights write; null if it has none.",
    },
    "source_name": {"type": "string", "description": "What dbt sources call its raw database."},
    "schema": {
        "type": ["string", "null"],
        "description": "The schema dbt builds into; null for dbt's default.",
        "examples": ["prod"],
    },
    "dbt_target": {"type": "string"},
    "dbt_version": {
        "type": ["string", "null"],
        "description": "With a target database: a pinned version, e.g. 2.0.11, or null.",
    },
    "source_databases": {
        **SOURCE_DATABASES,
        "description": "The source databases its dbt builds read, the whole list, replacing what's"
        " there. Its own raw database is always read, and isn't in the list.",
    },
    "production": {
        "type": "boolean",
        "description": "Whether it's the project's production. Marking one moves the mark from the"
        " environment that had it.",
    },
    "active": {
        "type": "boolean",
        "description": "False switches it off without deleting it: nothing starts its jobs, queued runs are cancelled,"
        " its flights' schedules are cleared in MotherDuck, and it's left out of lists. Each job keeps its own"
        " enabled setting for when it's switched back on. Production and the semantic layer's environment stay"
        " active.",
    },
    "for_viewers": {
        "type": "boolean",
        "description": "Whether viewers see its jobs' health and when its data was last built.",
    },
    "github_deployments": {
        "type": "boolean",
        "description": "Whether its runs that ship code are reported to GitHub as deployments.",
    },
    "alert_recipients": {
        "type": "array",
        "items": {"type": "string"},
        "description": "The environment's alert recipients: the whole list, replacing what's there.",
    },
    "flight_database_key": {
        "type": ["string", "null"],
        "description": "With a raw database: the config key every deploy sets to it, such as"
        " TARGET_DATABASE; null when its flights don't read their database from config.",
    },
    "snapshot_keep_days": {
        "type": "integer",
        "description": "With a raw database: how many days a deploy's named snapshot keeps its name.",
    },
    "deploy_without_snapshot": {
        "type": "boolean",
        "description": "With a raw database: whether a deploy goes ahead when it can't take a snapshot first.",
    },
    "pr_flight_minutes": {
        "type": "integer",
        "description": "With a raw database: the longest a pull request's run of a changed flight may take.",
    },
    "flight_check_minutes": {
        "type": "integer",
        "description": "With a raw database: how often, in minutes (1 to 1,440), to look for flight runs started"
        " outside {{app}} while none is going. Each look wakes the account's duckling.",
    },
}


def _flights_id(call: Call, project: str, value: str) -> int:
    elsewhere, _, slug = value.rpartition("/")
    row = call.conn.execute(
        "select e.id, e.project_id from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.raw_database is not null",
        (elsewhere or project, slug),
    ).fetchone()
    if row is None or not call.identity.sees(row["project_id"]):
        raise ToolError("invalid", f"There's no environment {value} with raw data.")
    return row["id"]


def _sources(call: Call, env: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The source databases to give an environment, or None to leave them."""
    if "source_databases" not in call.args:
        return None
    rows = local.parse_sources(call.args["source_databases"] or [])
    for source in rows:
        if flights := source.pop("flights"):
            source["reads_from_id"] = _flights_id(call, env["project_slug"], flights)
    if any(r["reads"] == "file" for r in rows):
        raise ToolError("invalid", "source_databases: only local development targets read local files.")
    return rows


def _targets(call: Call, project: dict[str, Any]) -> list[dict[str, Any]]:
    """The local development targets a call gives."""
    rows = []
    for t in call.args["targets"]:
        row = local.parse_target(t)
        for source in row["sources"]:
            if flights := source.pop("flights"):
                source["reads_from_id"] = _flights_id(call, project["slug"], flights)
        if "source_databases" not in t:
            row["sources"] = ingest.new_sources(call.conn, project["id"])
        rows.append(row)
    if problems := routes_local.check_targets(rows, environments.flights_namer(call.conn, project["id"])):
        raise ToolError("invalid", "targets: " + " ".join(problems))
    return rows


LOCAL_CHANGES = {
    "targets": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "builds_into": {"type": "string", "enum": ["motherduck", "file"]},
                "database": {"type": "string"},
                "schema": {"type": ["string", "null"]},
                "default": {"type": "boolean"},
                "source_databases": {
                    **SOURCE_DATABASES,
                    "description": "What it reads: what production reads if left out.",
                },
            },
            "required": ["name", "builds_into", "database"],
        },
        "description": "The profile's targets: the whole list, replacing what's there. An empty list turns local"
        " development off.",
    },
    "threads": {
        "type": "integer",
        "description": "How many models a developer's dbt builds at once.",
        "examples": [8],
    },
    "profile_name": {
        "type": ["string", "null"],
        "description": "The dbt profile's name. Each dbt run replaces it with the one in dbt_project.yml.",
    },
    "developers": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": list(reconcile.GRANTEE_TYPES)},
                "name": {"type": "string"},
            },
            "required": ["type", "name"],
        },
        "description": "The MotherDuck users and roles to grant what the targets read: the whole list, replacing"
        " what's there.",
    },
}


@tool(
    "update_local_development",
    "admin",
    "Change Local Development Settings",
    "Change where a project's developers build on their own machines: the targets of the profiles.yml they download,"
    " its threads and profile name, and who is granted what the targets read. Only what's given changes. The grants"
    " reach MotherDuck once someone applies a reconcile plan. Returns what changed.",
    {"project": PROJECT, **LOCAL_CHANGES},
    read_only=False,
    destructive=True,
)
def update_local_development(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    a = call.args
    have = local.settings(call.conn, project["id"])
    values, errs = routes_local.validate({k: a.get(k, have[k]) for k in ("threads", "profile_name")})
    if errs:
        raise _form_errors(errs)
    values["targets"] = _targets(call, project) if "targets" in a else have["targets"]
    wanted = [(d["type"], str(d["name"]).strip()) for d in a.get("developers") or []]
    for kind, name in wanted:
        if kind not in reconcile.GRANTEE_TYPES or not reconcile.GRANTEE.match(name):
            raise ToolError("invalid", f"developers: {name or '(nobody)'} needs a user or role name.")
    with call.conn.transaction():
        changed = local.save(call.conn, project, values, call.actor_id, call.via)
        changes = [
            f"{k.replace('_', ' ')}: {changed[k]['from']} → {changed[k]['to']}"
            for k in ("profile_name", "threads")
            if k in changed
        ]
        if "targets" in changed:
            changes.append(f"targets: {', '.join(changed['targets']) or 'none'}")
        if "developers" in a and local.save_developers(call.conn, project, wanted, call.actor_id, call.via):
            changes.append(f"developers: {', '.join(name for _, name in wanted) or 'none'}")
    return {"changed": changes or ["Nothing: it already was that way."], **get_local_development(call)}


@tool(
    "update_environment",
    "admin",
    "Change an Environment",
    "Change an environment's ref, databases, schema, dbt target and version, the source databases it reads, whether"
    " viewers see it, whether it's active and its alert recipients. Only what's given changes. Its connection and token can only be changed in the UI."
    " Returns what changed.",
    {"project": PROJECT, "environment": ENVIRONMENT, **ENVIRONMENT_CHANGES},
    ("environment",),
    read_only=False,
    destructive=True,
)
def update_environment(call: Call) -> dict[str, Any]:
    env = _environment(call)
    a = call.args
    switched = []
    if (
        a.get("active") is False
        and env["active"]
        and (reason := environments.deactivate_blocker(call.conn, env))
    ):
        raise ToolError("invalid", f"active: {reason}")
    # Switched on first, so it can be made production in the same call; switched off last.
    if a.get("active") is True and environments.set_active(call.conn, env, True, call.actor_id, call.via):
        env = {**env, "active": True}
        switched.append("active: False → True")
    sources = _sources(call, env)
    form = {
        "slug": env["slug"],
        "name": env["name"],
        "ref_kind": a.get("follows", env["ref_kind"]),
        "ref_name": a.get("ref_name", env["ref_name"]) or "",
        "target_database": a.get("database", env["target_database"]) or "",
        "raw_database": a.get("raw_database", env["raw_database"]) or "",
        "dbt_target": a.get("dbt_target", env["dbt_target"]) or "",
        "dbt_schema": (a["schema"] or "") if "schema" in a else env["dbt_schema"] or "",
        "dbt_version": (a["dbt_version"] or "") if "dbt_version" in a else env["dbt_version"] or "",
        "source_name": a.get("source_name", env["source_name"]) or "",
        "production": "on" if a.get("production", env["production"]) else "",
        "for_viewers": "on" if a.get("for_viewers", env["for_viewers"]) else "",
        "github_deployments": "on" if a.get("github_deployments", env["github_deployments"]) else "",
        "flight_database_key": (a["flight_database_key"] or "")
        if "flight_database_key" in a
        else env["flight_database_key"] or "",
        "snapshot_keep_days": str(a.get("snapshot_keep_days", env["snapshot_keep_days"])),
        "pr_flight_minutes": str(a.get("pr_flight_minutes", env["pr_flight_minutes"])),
        "flight_check_minutes": str(a.get("flight_check_minutes", env["flight_check_minutes"])),
        "deploy_without_snapshot": "on"
        if a.get("deploy_without_snapshot", env["deploy_without_snapshot"])
        else "",
    }
    values, errs = environments.validate(form, existing=True)
    errs = {**environments.in_use_problems(call.conn, env, values), **errs}
    if errs:
        raise _form_errors(errs)
    if not values["target_database"]:
        if sources:
            raise ToolError(
                "invalid", "source_databases: it has no target database, so no dbt builds read them."
            )
        sources = []
    if problems := environments.source_problems(
        call.conn,
        values,
        sources if sources is not None else ingest.sources(call.conn, env["id"]),
        env["project_id"],
        env["id"],
    ):
        raise ToolError("invalid", "source_databases: " + " ".join(problems))
    changed = {k: {"from": env[k], "to": values[k]} for k in environments.SAVED if env[k] != values[k]}
    changes = [f"{k.replace('_', ' ')}: {v['from']} → {v['to']}" for k, v in changed.items()]
    before = ingest.all_read(call.conn, env)
    if sources is not None and ingest.save_sources(call.conn, env["id"], sources):
        described = local.describe_sources(call.conn, env["project_id"], sources)
        changes.append("source databases: " + ", ".join(str(x["source"]) for x in described))
        environments.saved(call.conn, {**env, **values}, env["project_id"])
        for flights in before:
            reconcile.supersede(call.conn, flights["project_id"])
        operations.record(
            call.conn,
            call.actor_id,
            "environment.sources",
            "environment",
            env["slug"],
            {"to": described},
            call.via,
        )
    if changed:
        environments.take_production(call.conn, env["project_id"], env["id"], values["production"])
        call.conn.execute(
            f"update environments set {', '.join(f'{k} = %s' for k in environments.SAVED)}, updated_at = now()"
            " where id = %s",
            [*(values[k] for k in environments.SAVED), env["id"]],
        )
        environments.saved(call.conn, {**env, **values}, env["project_id"])
        environments.redeploy_flights(call.conn, env, values, call.actor_id, via=call.via)
        environments.forget_build(call.conn, env, values)
        for flights in before:
            reconcile.supersede(call.conn, flights["project_id"])
        operations.record(
            call.conn, call.actor_id, "environment.update", "environment", env["slug"], changed, call.via
        )
    if "alert_recipients" in a:
        wanted = [str(e).strip().lower() for e in a["alert_recipients"] or []]
        bad = [e for e in wanted if not alerts.valid_email(e)]
        if bad:
            raise ToolError("invalid", f"alert_recipients: {', '.join(bad)} isn't an email address.")
        have = {
            r["email"]: r["id"]
            for r in call.conn.execute(
                "select id, email from alert_recipients where environment_id = %s", (env["id"],)
            )
        }
        for email in sorted(set(wanted) - set(have)):
            call.conn.execute(
                "insert into alert_recipients (environment_id, email) values (%s, %s)", (env["id"], email)
            )
            operations.record(
                call.conn,
                call.actor_id,
                "alert_recipient.add",
                "environment",
                env["id"],
                {"email": email},
                call.via,
            )
            changes.append(f"alerts go to {email}")
        for email in sorted(set(have) - set(wanted)):
            call.conn.execute("delete from alert_recipients where id = %s", (have[email],))
            operations.record(
                call.conn,
                call.actor_id,
                "alert_recipient.remove",
                "environment",
                env["id"],
                {"email": email},
                call.via,
            )
            changes.append(f"alerts no longer go to {email}")
    if a.get("active") is False and environments.set_active(call.conn, env, False, call.actor_id, call.via):
        switched.append("active: True → False")
    changes = [*switched, *changes]
    if changes:
        call.conn.execute("update environments set updated_at = now() where id = %s", (env["id"],))
    call.args = {"project": env["project_slug"], "environment": env["slug"]}
    return {"changed": changes or ["Nothing: it already was that way."], **get_environment(call)}


# Projects, environments and connections: importing and deleting. Deleting removes Duckbuild's records only; nothing
# in MotherDuck is dropped, so reconcile's rule that a drop waits for a person still holds.


def _confirm(call: Call, expected: str, what: str) -> None:
    """A delete names what it deletes twice, as the UI's confirm box does, so a slip can't delete the wrong thing."""
    if call.text("confirm") != expected:
        raise ToolError("invalid", f"confirm must be {what}, {expected}, to delete it.")


def _unlimited(call: Call, action: str) -> None:
    if call.identity.projects is not None:
        raise ToolError(
            "forbidden", f"A token limited to some projects can't {action}: that reaches beyond its projects."
        )


@tool(
    "import_project",
    "admin",
    "Import a Project",
    "Make a new project from a project export, the JSON a project's Export button downloads: its environments with"
    " their source databases, databases, shares and grants, jobs and schedules, alert recipients, and the"
    " connections they use, matched by name. A connection that doesn't exist is added without a token, which only"
    " the UI can set. The file is checked as strictly as the import form, and any problem imports nothing. It"
    " changes nothing in MotherDuck. A token limited to some projects can't import one.",
    {
        "file": {"type": "object", "description": "The export, as a JSON object."},
        "slug": {"type": "string", "description": "The new project's slug, instead of the file's."},
        "name": {"type": "string", "description": "The new project's name, instead of the file's."},
    },
    ("file",),
    read_only=False,
)
def import_project(call: Call) -> dict[str, Any]:
    _unlimited(call, "make a project")
    file = call.args.get("file")
    try:
        if not isinstance(file, dict):
            raise portable.NotImportable(["file should be the export, as a JSON object."])
        doc = portable.parse(json.dumps(file).encode())
        plan = portable.plan_import(call.conn, doc, call.text("slug") or "", call.text("name") or "")
        made = portable.apply_import(call.conn, call.settings, call.actor_id, plan, call.via)
    except portable.NotImportable as e:
        raise ToolError("invalid", " ".join(e.problems)) from None
    except errors.UniqueViolation:
        raise ToolError(
            "conflict", "Another project took this slug while the file was being imported. Try again."
        ) from None
    project = made["project"]
    added = [c["name"] for c in made["added"]]
    result = f"Imported {project['name']}."
    if added:
        result += (
            f" Set a token for {', '.join(added)} on the Connections page before its environments can run."
        )
    return {
        "project": project["slug"],
        "name": project["name"],
        "environments": [e["values"]["slug"] for e in plan["environments"]],
        "jobs": sum(len(e["jobs"]) for e in plan["environments"]),
        "connections_added": added,
        "warnings": made["warnings"],
        "result": result,
        "url": _url(call, f"/admin/projects/{project['slug']}"),
    }


@tool(
    "move_to_environment",
    "admin",
    "Move Flights, Guides or Dives",
    "Move all of an environment's flights, guides or dives to another environment of its project, as the Move pages"
    " do. Flights need one with a raw database and keep their run history; its next deploy puts them in its"
    " MotherDuck account, with their schedules paused until they're resumed. Guides and dives need one on the same"
    " connection. From then on they're deployed or published from what the new environment follows, so check that it"
    " isn't behind the old one: a release can be older than a branch. Anything gone from the repository stays.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT | {"description": "The slug of the environment they're in now."},
        "what": {"type": "string", "enum": list(moves.KINDS), "examples": ["flights"]},
        "to": {"type": "string", "description": "The other environment's slug.", "examples": ["prod"]},
        "join_histories": {
            "type": "boolean",
            "description": "When the other environment has flights by the same names: join their run histories,"
            " keeping the other environment's schedules and settings. Default false, which refuses the move.",
        },
    },
    ("environment", "what", "to"),
    read_only=False,
    destructive=True,
)
def move_to_environment(call: Call) -> dict[str, Any]:
    env = _environment(call)
    what = call.text("what")
    if what not in moves.KINDS:
        raise ToolError("invalid", f"what is one of {', '.join(moves.KINDS)}.")
    slug = call.text("to")
    able = moves.destinations(call.conn, env, what)
    to = next((d for d in able if d["slug"] == slug), None)
    if to is None:
        needs = "a raw database" if what == moves.FLIGHTS else f"{env['name']}'s connection"
        others = ", ".join(d["slug"] for d in able) or "none"
        raise ToolError(
            "invalid",
            f"{slug} can't take them: it has to be another environment of {env['project_name']} with {needs}."
            f" Those that can: {others}.",
        )
    try:
        with call.conn.transaction():
            moved = moves.move(
                call.conn,
                env,
                to,
                what,
                call.actor_id,
                join=call.args.get("join_histories") is True,
                via=call.via,
            )
    except moves.SameNames as e:
        raise ToolError(
            "conflict",
            f"{to['name']} already has {', '.join(e.names)}. Pass join_histories to join their run histories.",
        ) from e
    except moves.CantMove as e:
        raise ToolError("conflict", str(e)) from e
    then = "deployed there by its next deploy" if what == moves.FLIGHTS else "published by its next publish"
    return {
        "project": env["project_slug"],
        "what": what,
        "from": env["slug"],
        "to": to["slug"],
        "moved": moved,
        "result": f"Moved to {to['name']}. They're {then}, from its {_follows(to)}.",
        "url": _url(call, f"/{env['project_slug']}/{to['slug']}"),
    }


@tool(
    "delete_job",
    "admin",
    "Delete a Job",
    "Delete a job, with its schedules. Its past runs stay in the run history; pause_job stops it and keeps it."
    " confirm must be the job's name.",
    {
        "job_id": JOB_ID,
        "confirm": {"type": "string", "description": "The job's name again.", "examples": ["Nightly Build"]},
    },
    ("job_id", "confirm"),
    read_only=False,
    destructive=True,
)
def delete_job(call: Call) -> dict[str, Any]:
    job = _job(call, call.required_number("job_id"))
    _confirm(call, job["name"], "the job's name")
    operations.delete_job(call.conn, job, call.actor_id, call.via)
    return {
        "job_id": job["id"],
        "result": f"Deleted {job['name']} from {job['environment_name']}. Its past runs are kept.",
    }


@tool(
    "delete_environment",
    "admin",
    "Delete an Environment",
    "Delete an environment from {{app}}, with its jobs, runs and history there. Only {{app}}'s record goes: its"
    " databases, shares, flights, guides and dives in MotherDuck are left alone, and its connection stays."
    " confirm must be the environment's slug.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "confirm": {"type": "string", "description": "The environment's slug again.", "examples": ["prod"]},
    },
    ("environment", "confirm"),
    read_only=False,
    destructive=True,
)
def delete_environment(call: Call) -> dict[str, Any]:
    env = _environment(call)
    _confirm(call, env["slug"], "the environment's slug")
    environments.remove(call.conn, env, call.actor_id, call.via)
    return {
        "project": env["project_slug"],
        "environment": env["slug"],
        "result": f"Deleted {env['name']} from {env['project_name']}. Nothing in MotherDuck changed.",
    }


@tool(
    "delete_project",
    "admin",
    "Delete a Project",
    "Delete a project from {{app}} once it has no environments (delete_environment removes them). Only"
    " {{app}}'s record goes: the repository and MotherDuck are left alone. confirm must be the project's slug.",
    {
        "project": PROJECT | {"description": "The project's slug."},
        "confirm": {"type": "string", "description": "The project's slug again.", "examples": ["analytics"]},
    },
    ("project", "confirm"),
    read_only=False,
    destructive=True,
)
def delete_project(call: Call) -> dict[str, Any]:
    project = _project(call, call.text("project"))
    _confirm(call, project["slug"], "the project's slug")
    project = call.conn.execute(
        "select p.*, (select count(*) from environments e where e.project_id = p.id) as environment_count"
        " from projects p where p.id = %s",
        (project["id"],),
    ).fetchone()
    if problem := routes_projects.project_delete_problem(project):
        raise ToolError("conflict", f"{problem} list_environments shows them.")
    routes_projects.remove_project(call.conn, project, call.actor_id, call.via)
    return {
        "project": project["slug"],
        "result": f"Deleted {project['name']}. Nothing in MotherDuck changed.",
    }


@tool(
    "delete_connection",
    "admin",
    "Delete a Connection",
    "Delete a connection that no environment and no project's semantic layer uses, with the token {{app}} keeps"
    " for it. The MotherDuck account and its tokens there are left alone. confirm must be the connection's name."
    " A token limited to some projects can't delete one, since connections are shared across projects.",
    {
        "connection": {
            "type": "string",
            "description": "The connection's name, as list_connections gives it.",
            "examples": ["Analytics prod"],
        },
        "confirm": {
            "type": "string",
            "description": "The connection's name again.",
            "examples": ["Analytics prod"],
        },
    },
    ("connection", "confirm"),
    read_only=False,
    destructive=True,
)
def delete_connection(call: Call) -> dict[str, Any]:
    _unlimited(call, "delete a connection")
    name = call.text("connection")
    connection = call.conn.execute(
        "select c.*, (select count(*) from environments e where e.connection_id = c.id) as environment_count"
        " from connections c where c.name = %s",
        (name,),
    ).fetchone()
    if connection is None:
        raise ToolError("not_found", f"There's no connection {name}. list_connections shows them.")
    _confirm(call, connection["name"], "the connection's name")
    if problem := routes_projects.connection_delete_problem(call.conn, connection):
        raise ToolError("conflict", problem)
    routes_projects.remove_connection(call.conn, connection, call.actor_id, call.via)
    return {
        "connection": connection["name"],
        "result": f"Deleted {connection['name']}. Nothing in MotherDuck changed.",
    }


# Updates


# How long get_updates waits for the updater to answer the check it asks for. The updater looks every 15 seconds.
CHECK_WAIT = 20.0


def _check_now(call: Call) -> None:
    """Ask the updater to check for a new version now, and wait for it, so a version published since its last check
    is found. Not when an updater isn't running to answer, a check finished in the last minute, or an update is
    starting or under way, so polling while one installs doesn't keep asking."""
    asked = call.conn.execute(
        "update instance set update_check_requested_at = coalesce(update_check_requested_at, now())"
        " where updater_seen_at > now() - interval '2 minutes' and update_install_requested_at is null"
        " and (update_checked_at is null or update_checked_at < now() - interval '1 minute')"
        " and not exists (select 1 from updates where status in ('waiting', 'installing', 'rolling_back'))"
        " returning 1"
    ).fetchone()
    if asked is None:
        return
    # Commit the request so the updater sees it, then look for its answer on a fresh transaction each time.
    call.release()
    deadline = time.monotonic() + CHECK_WAIT
    while time.monotonic() < deadline:
        time.sleep(0.5)
        pending = call.conn.execute("select update_check_requested_at from instance").fetchone()
        call.release()
        if pending is None or pending["update_check_requested_at"] is None:
            return


def _instance(call: Call) -> dict[str, Any]:
    row = call.conn.execute("select * from instance").fetchone()
    assert row is not None
    return row


@tool("get_version", "read", "Get the Version", "The Duckbuild version this instance runs.", read_only=True)
def get_version(call: Call) -> dict[str, Any]:
    instance = _instance(call)
    return {
        "version": instance["update_running_version"]
        or updates.describe(call.settings.version, call.settings.revision)
    }


@tool(
    "get_updates",
    "read",
    "Get Updates",
    "Check for a new version of Duckbuild on the track set in Settings › Updates, and say what this instance runs, the"
    " newest version found, and how an update going now or the last one went. It asks the updater to check, unless it"
    " did in the last minute or an update is under way, and waits up to 20 seconds for it: status is checking when"
    " it hasn't answered yet, so call again. After install_update, poll this until status is idle: the API stops"
    " answering for a moment while the services restart, so try again when a call fails.",
    read_only=True,
)
def get_updates(call: Call) -> dict[str, Any]:
    _check_now(call)
    instance = _instance(call)
    active = updates.active(call.conn)
    last = next(iter(updates.history(call.conn, 1)), None)
    if active:
        status = active["status"]
    elif instance["update_check_requested_at"]:
        status = "checking"
    else:
        status = "starting" if instance["update_install_requested_at"] else "idle"
    found = updates.available(instance)
    return {
        "running_version": instance["update_running_version"]
        or updates.describe(call.settings.version, call.settings.revision),
        "available_version": instance["update_available_version"] if found else None,
        "blocked": instance["update_blocked"] if found else None,
        "status": status,
        "waiting_on_runs": updates.running_runs(call.conn) if status == "waiting" else 0,
        "track": updates.track(instance),
        "mode": instance["update_mode"],
        "updater_running": updates.updater_running(instance),
        "checked_at": instance["update_checked_at"],
        "check_error": instance["update_check_error"],
        "last_update": {
            "from_version": last["from_version"],
            "to_version": last["to_version"],
            "status": last["status"],
            # What follows the first line is the services' own log, which stays in the UI.
            "error": last["error"].split("\n", 1)[0] if last["error"] else None,
            "requested_by": last["requested_by_name"],
            "started_at": last["started_at"],
            "finished_at": last["finished_at"],
        }
        if last
        else None,
    }


@tool(
    "install_update",
    "admin",
    "Install an Update",
    "Check for a new version of Duckbuild on the track set in Settings › Updates and install it if there is one,"
    " whatever the update window. New runs wait while running ones finish, then every service restarts, so the API"
    " is away for a moment. get_updates follows it. A token limited to some projects can't install one.",
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=True,
)
def install_update(call: Call) -> dict[str, Any]:
    _unlimited(call, "install an update")
    if not updates.updater_running(_instance(call)):
        raise ToolError("unavailable", "The updater isn't running, so nothing can be checked or installed.")
    if active := updates.active(call.conn):
        raise ToolError(
            "conflict", f"An update to {active['to_version']} is already going. get_updates follows it."
        )
    updates.request_check(call.conn)
    updates.request_install(call.conn, call.actor_id)
    operations.record(call.conn, call.actor_id, "instance.update.install", "instance", None, via=call.via)
    return {"result": "Checking for a new version, to install if there is one. get_updates follows it."}


# Flights

FLIGHT = {
    "type": "string",
    "description": "The flight's name, from list_flights.",
    "examples": ["orders_sync"],
}
FLIGHT_RUN_ID = {
    "type": "integer",
    "description": "{{app}}'s id for a flight run, from list_flight_runs or run_flight.",
    "examples": [88],
}


def _flight_url(call: Call, env: dict[str, Any], name: str) -> str:
    return _url(call, alerts.flight_path(env["project_slug"], env["slug"], name))


def _flight(call: Call) -> tuple[dict[str, Any], dict[str, Any]]:
    env = _environment(call, "flights")
    name = call.text("flight")
    if not name:
        raise ToolError("invalid", "flight is required.")
    flight = call.conn.execute(
        "select * from flights where environment_id = %s and name = %s", (env["id"], name)
    ).fetchone()
    if flight is None:
        raise ToolError("not_found", f"{env['name']} has no flight {name}. list_flights shows them.")
    return env, flight


def _flight_run(call: Call) -> dict[str, Any]:
    run_id = call.required_number("flight_run_id")
    run = call.conn.execute(
        "select r.*, p.slug as project_slug from flight_runs r join projects p on p.id = r.project_id where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None or not call.identity.sees(run["project_id"]):
        raise ToolError("not_found", f"There's no flight run {run_id}. list_flight_runs shows them.")
    return run


def _flight_run_summary(call: Call, r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"],
        "run_number": r["run_number"],
        "environment": r["environment_slug"],
        "pull_request": None,
        "status": r["status"],
        "scheduled": r["is_scheduled"],
        "started_by": r["started_by"],
        "flight_version": r["flight_version"],
        "exit_code": r["exit_code"],
        "error": r["error"],
        "created_at": r["created_at"],
        "started_at": r["started_at"],
        "ended_at": r["ended_at"],
        "url": _url(call, f"/runs/flights/{r['id']}"),
    }


# A pull request's runs of flights, with the pull request each was for.
PR_FLIGHT_RUNS = (
    "select x.*, r.pr_number, r.project_id, r.number as check_run_number, p.slug as project_slug,"
    " e.slug as environment_slug from pull_request_flight_runs x"
    " join runs r on r.id = x.run_id join environments e on e.id = r.environment_id join projects p on p.id = r.project_id"
)


def _pr_flight_run_summary(call: Call, r: dict[str, Any]) -> dict[str, Any]:
    run = {**r, "is_scheduled": False, "started_by": None}
    return {
        **_flight_run_summary(call, run),
        "pull_request": r["pr_number"],
        "url": _run_url(call, r["project_slug"], r["check_run_number"]) + f"/flights/{r['id']}",
    }


@tool(
    "list_flights",
    "read",
    "List Flights",
    "The flights an environment deploys, with each one's version, latest run and what runs it: its schedule in MotherDuck and the"
    " jobs with a step that does. A flight that's"
    " no longer in the repository stays deployed in MotherDuck and shows missing_since.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=True,
)
def list_flights(call: Call) -> dict[str, Any]:
    env = _environment(call, "flights")
    rows = call.conn.execute(
        "select f.*, r.id as run_id, r.status as last_status,"
        " coalesce(r.started_at, r.created_at) as last_run_at from flights f"
        " left join lateral (select * from flight_runs x where x.flight_id = f.id"
        "   order by x.run_number is null desc, coalesce(x.started_at, x.created_at) desc, x.id desc limit 1) r on true"
        " where f.environment_id = %s order by lower(f.name)",
        (env["id"],),
    ).fetchall()
    flight_starts.add_to(call.conn, env["id"], rows)
    return {
        "environment": env["slug"],
        "flights_dir": env["flights_dir"],
        "flights": [
            {
                "name": f["name"],
                "path": f["path"],
                "motherduck_id": str(f["flight_id"]) if f["flight_id"] else None,
                "version": f["version"],
                "deployed_sha": f["deployed_sha"],
                "deployed_at": f["deployed_at"],
                "missing_since": f["missing_since"],
                "failing": f["alert_state"] == "failing",
                "last_run": {"id": f["run_id"], "status": f["last_status"], "started_at": f["last_run_at"]}
                if f["run_id"]
                else None,
                **_flight_start_summary(f),
                "cadence": _cadence(f),
                "url": _flight_url(call, env, f["name"]),
            }
            for f in rows
        ],
    }


@tool(
    "list_flight_runs",
    "read",
    "List a Flight's Runs",
    "A flight's runs in MotherDuck, newest first, as {{app}} last read them (about once a minute, more often"
    " while one is going). With pull_request, the finished runs its CI jobs made of the flight instead.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "flight": FLIGHT,
        "pull_request": {
            "type": "integer",
            "description": "Only this pull request's runs of the flight, which list_flight_runs otherwise leaves out.",
            "examples": [128],
        },
        "limit": LIMIT,
    },
    ("environment", "flight"),
    read_only=True,
)
def list_flight_runs(call: Call) -> dict[str, Any]:
    if (number := call.number("pull_request", None, 1)) is not None:
        # A flight the pull request adds isn't deployed yet, so it's found by its runs alone.
        env = _environment(call, "flights")
        name = call.text("flight")
        rows = call.conn.execute(
            f"{PR_FLIGHT_RUNS} where r.environment_id = %s and r.pr_number = %s and x.name = %s"
            " order by x.id desc limit %s",
            (env["id"], number, name, _limit(call)),
        ).fetchall()
        return {"flight": name, "runs": [_pr_flight_run_summary(call, r) for r in rows]}
    _, flight = _flight(call)
    rows = call.conn.execute(
        "select * from flight_runs where flight_id = %s order by run_number is null desc,"
        " coalesce(started_at, created_at) desc, id desc limit %s",
        (flight["id"], _limit(call)),
    ).fetchall()
    return {
        "flight": flight["name"],
        "runs": [_flight_run_summary(call, r) for r in rows],
    }


@tool(
    "get_flight_run",
    "read",
    "Get a Flight Run",
    "One flight run with its log, read from MotherDuck once the run finished. Long logs keep their last lines. A pull"
    " request's run has its id in its CI job's log and in list_flight_runs.",
    {"flight_run_id": FLIGHT_RUN_ID},
    ("flight_run_id",),
    read_only=True,
    untrusted=("log",),
)
def get_flight_run(call: Call) -> dict[str, Any]:
    run = call.conn.execute(
        f"{PR_FLIGHT_RUNS} where x.id = %s", (call.required_number("flight_run_id"),)
    ).fetchone()
    if run is not None and call.identity.sees(run["project_id"]):
        name, summary = run["name"], _pr_flight_run_summary(call, run)
    else:
        run = _flight_run(call)
        name = run["flight_name"]
        summary = _flight_run_summary(call, run)
    return {
        "flight": name,
        **summary,
        "finished": run["status"] in flights_module.FINISHED,
        "log": ansi.strip(run["log"]) if run["log"] is not None else None,
        "log_truncated": run["log_truncated"],
        "wrote": run["wrote"],
        "no_rows": run["empty"] or [],
    }


@tool(
    "deploy_flights",
    "operate",
    "Deploy Flights",
    "Queue a deploy of an environment's flights, without a job: it checks out what the environment follows and pushes each flight"
    " that differs from what's in MotherDuck, as the environment's MotherDuck account. A deploy already waiting is"
    " returned instead of queueing another. Follow it with get_run.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=False,
    open_world=True,
)
def deploy_flights(call: Call) -> dict[str, Any]:
    env = _environment(call, "flights")
    run_id, new = operations.deploy_flights(call.conn, env["id"], "manual", call.actor_id, call.via)
    return {
        **_queued(call, run_id),
        "result": "Queued a deploy."
        if new
        else "A deploy was already waiting; it will deploy the newest commit.",
    }


@tool(
    "preview_flights_deploy",
    "operate",
    "Preview a Flights Deploy",
    "Queue a preview of deploying an environment's flights: it checks out what the environment follows and lists, flight"
    " by flight, what a deploy would change (fields, config keys with old and new values, grants, and whether it"
    " would run). It changes nothing in MotherDuck. Follow it with get_run.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=False,
    open_world=True,
)
def preview_flights_deploy(call: Call) -> dict[str, Any]:
    env = _environment(call, "flights")
    run_id = operations.preview_flights(call.conn, env["id"], call.actor_id, call.via)
    return {**_queued(call, run_id), "result": "Queued a preview."}


@tool(
    "list_guides",
    "read",
    "List Guides",
    "The guides an environment publishes to MotherDuck, each with the file it comes from, its topic (the"
    " file's folder), who it's shared with and the version published. A guide that's no longer in the repository"
    " stays in MotherDuck and shows missing_since.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=True,
)
def list_guides(call: Call) -> dict[str, Any]:
    env = _environment(call)
    rows = call.conn.execute(
        "select * from guides where environment_id = %s order by topic nulls first, lower(title)",
        (env["id"],),
    ).fetchall()
    return {
        "environment": env["slug"],
        "guides_dir": env["guides_dir"],
        "guides": [
            {
                "title": g["title"],
                "path": g["path"],
                "topic": g["topic"],
                "motherduck_id": str(g["guide_id"]),
                "access": g["access"],
                "version": g["version"],
                "published_sha": g["published_sha"],
                "published_at": g["published_at"],
                "missing_since": g["missing_since"],
            }
            for g in rows
        ],
        "total": len(rows),
    }


@tool(
    "publish_guides",
    "operate",
    "Publish Guides",
    "Queue a publish of the guides from an environment, without a job: it checks out what the environment follows, checks every guide, and"
    " publishes each one that differs from MotherDuck, as the environment's MotherDuck account. A mistake in any"
    " guide publishes none. A publish already waiting is returned instead of queueing another. Follow it with"
    " get_run.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=False,
    open_world=True,
)
def publish_guides(call: Call) -> dict[str, Any]:
    env = _environment(call)
    run_id, new = operations.publish_guides(call.conn, env["id"], "manual", call.actor_id, call.via)
    return {
        **_queued(call, run_id),
        "result": "Queued a publish."
        if new
        else "A publish was already waiting; it will publish the newest commit.",
    }


@tool(
    "list_dives",
    "read",
    "List Dives",
    "The dives an environment publishes to MotherDuck, each with the folder it comes from, its status, who"
    " it's shared with and the version published. A dive that's no longer in the repository stays in MotherDuck"
    " and shows missing_since.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=True,
)
def list_dives(call: Call) -> dict[str, Any]:
    env = _environment(call)
    rows = call.conn.execute(
        "select * from dives where environment_id = %s order by lower(title), path", (env["id"],)
    ).fetchall()
    return {
        "environment": env["slug"],
        "dives_dir": env["dives_dir"],
        "dives": [
            {
                "title": d["title"],
                "path": d["path"],
                "motherduck_id": str(d["dive_id"]),
                "status": d["status"],
                "access": d["access"],
                "version": d["version"],
                "published_sha": d["published_sha"],
                "published_at": d["published_at"],
                "missing_since": d["missing_since"],
            }
            for d in rows
        ],
        "total": len(rows),
    }


@tool(
    "publish_dives",
    "operate",
    "Publish Dives",
    "Queue a publish of the dives from an environment, without a job: it checks out what the environment follows, checks every dive, and"
    " publishes each one that differs from MotherDuck, as the environment's MotherDuck account. A mistake in any"
    " dive publishes none. A publish already waiting is returned instead of queueing another. Follow it with"
    " get_run.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=False,
    open_world=True,
)
def publish_dives(call: Call) -> dict[str, Any]:
    env = _environment(call)
    run_id, new = operations.publish_dives(call.conn, env["id"], "manual", call.actor_id, call.via)
    return {
        **_queued(call, run_id),
        "result": "Queued a publish."
        if new
        else "A publish was already waiting; it will publish the newest commit.",
    }


@tool(
    "refresh_docs",
    "operate",
    "Refresh Docs",
    "Queue a docs refresh of an environment that builds with dbt: a maintenance task that checks out what the environment follows,"
    " parses the project and rebuilds its docs site, without running a job. A refresh or a run already waiting"
    " there is returned instead of queueing another, since it rebuilds the docs from the newest commit too.",
    {"project": PROJECT, "environment": ENVIRONMENT},
    ("environment",),
    read_only=False,
)
def refresh_docs(call: Call) -> dict[str, Any]:
    env = _environment(call, "dbt")
    waiting = tasks.docs_waiting(call.conn, env["id"])
    what, id = waiting or (
        "task",
        tasks.enqueue(
            call.conn, environment_id=env["id"], kind="docs", trigger="manual", triggered_by=call.actor_id
        ),
    )
    run = runs.numbered(call.conn, id) if what == "run" else None
    return {
        "task_id": id if what == "task" else None,
        "run": run["number"] if run else None,
        "result": "Queued a docs refresh."
        if not waiting
        else f"A {'docs refresh' if what == 'task' else 'run'} was already waiting; it will rebuild the docs.",
        "url": _url(call, run["path"] if run else f"/tasks/{id}"),
    }


@tool(
    "run_flight",
    "operate",
    "Run a Flight",
    "Start a run of a flight in MotherDuck now. It runs as the environment's MotherDuck account, with the flight's"
    " own settings and secrets. Returns {{app}}'s id for the run; follow it with get_flight_run.",
    {"project": PROJECT, "environment": ENVIRONMENT, "flight": FLIGHT},
    ("environment", "flight"),
    read_only=False,
    open_world=True,
)
def run_flight(call: Call) -> dict[str, Any]:
    env, flight = _flight(call)
    run_id = operations.start_flight(call.conn, flight, call.actor_id, call.via)
    return {
        "flight_run_id": run_id,
        "status": "requested",
        "url": f"{_flight_url(call, env, flight['name'])}/runs/{run_id}",
    }


@tool(
    "cancel_flight_run",
    "operate",
    "Cancel a Flight Run",
    "Cancel a flight run that hasn't started, or ask MotherDuck to stop one that has. A finished run is left as"
    " it is.",
    {"flight_run_id": FLIGHT_RUN_ID},
    ("flight_run_id",),
    read_only=False,
    destructive=True,
    idempotent=True,
)
def cancel_flight_run(call: Call) -> dict[str, Any]:
    run = _flight_run(call)
    outcome = operations.cancel_flight_run(call.conn, run["id"], call.actor_id, call.via)
    return {
        "flight_run_id": run["id"],
        "result": {"cancelled": "Cancelled before it started."}.get(
            outcome or "",
            "Asked MotherDuck to stop it."
            if outcome
            else f"Nothing to do: it had already finished ({run['status']}).",
        ),
    }


# Flight schedules


def _when(cron: str) -> str:
    return f"{schedules.describe(cron)} UTC"


def _cadence(f: dict[str, Any]) -> dict[str, Any]:
    return {
        "every": f["cadence"],
        "from_hour": f["cadence_from"],
        "weekday": f["cadence_weekday"],
        "timezone": f["cadence_timezone"],
        "description": cadence.describe(f),
    }


@tool(
    "set_flight_cadence",
    "operate",
    "Set a Flight's Cadence",
    "Set how often jobs run a flight, so a job can run often and load each source only as often as it needs: at most"
    " once in each period, the periods starting from from_hour in timezone (on weekday for weekly). A job's Run Flights"
    " step skips a flight that has already succeeded in its current period, so only what's downstream of what ran gets"
    " built. Run Now, flight commands, changed flights and a step with --every-run run it whatever this says.",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "flight": FLIGHT,
        "every": {
            "type": "string",
            "enum": ["every_run", *cadence.HOURS],
            "description": "every_run runs it on every job run.",
        },
        "from_hour": {"type": "integer", "minimum": 0, "maximum": 23, "description": "Default 0."},
        "weekday": {"type": "integer", "minimum": 0, "maximum": 6, "description": "0 is Monday. Default 0."},
        "timezone": {
            "type": "string",
            "description": "An IANA time zone. Default UTC.",
            "examples": ["Europe/London"],
        },
    },
    ("environment", "flight", "every"),
    read_only=False,
    idempotent=True,
)
def set_flight_cadence(call: Call) -> dict[str, Any]:
    env, flight = _flight(call)
    every = call.text("every")
    try:
        operations.set_flight_cadence(
            call.conn,
            flight,
            None if every == "every_run" else every,
            call.number("from_hour", 0, high=23) or 0,
            call.number("weekday", 0, high=6) or 0,
            call.text("timezone") or "UTC",
            call.actor_id,
            call.via,
        )
    except cadence.CadenceError as e:
        raise ToolError("invalid", str(e)) from None
    row = call.conn.execute("select * from flights where id = %s", (flight["id"],)).fetchone()
    assert row is not None
    return {
        "flight": flight["name"],
        "cadence": _cadence(row),
        "url": _flight_url(call, env, flight["name"]) + "#cadence",
    }


def _flight_start_summary(f: dict[str, Any]) -> dict[str, Any]:
    """What runs a flight, from flight_starts.add_to."""
    s = f["schedule"]
    return {
        "schedule": {
            "description": s["description"],
            "cron": s["cron"],
            "paused": s["paused"],
            "next_run_at": s["next_at"],
        }
        if s
        else None,
        "jobs": [
            {
                "id": j["id"],
                "name": j["name"],
                "enabled": j["enabled"],
                "schedules": [
                    {
                        "description": x["description"],
                        "cron": x["cron"],
                        "timezone": x["timezone"],
                        "paused": x["paused"],
                        "next_run_at": x["next_at"],
                    }
                    for x in j["schedules"]
                ],
            }
            for j in f["jobs"]
        ],
        "scheduled": not f["unscheduled"],
    }


def _flight_schedule_result(
    call: Call, env: dict[str, Any], flight: dict[str, Any], result: str
) -> dict[str, Any]:
    flight_starts.add_to(call.conn, env["id"], [flight])
    return {
        "flight": flight["name"],
        "result": result,
        "schedule": _flight_start_summary(flight)["schedule"],
        "url": f"{_flight_url(call, env, flight['name'])}#schedule",
    }


@tool(
    "set_flight_schedule",
    "operate",
    "Set a Flight's Schedule",
    "Set a flight's own schedule: its cron in MotherDuck, which starts it without {{app}}. A flight has one, in UTC,"
    " so this replaces what it had; one that's paused stays paused. To run a flight in another time zone, on several"
    " schedules, around blackout windows or before a build, use a job with a `run flights` step instead (create_job).",
    {
        "project": PROJECT,
        "environment": ENVIRONMENT,
        "flight": FLIGHT,
        "cron": {
            "type": "string",
            "description": "A five-field cron expression, in UTC.",
            "examples": ["15 5-18 * * *"],
        },
    },
    ("environment", "flight", "cron"),
    read_only=False,
    idempotent=True,
    open_world=True,
)
def set_flight_schedule(call: Call) -> dict[str, Any]:
    env, flight = _flight(call)
    had = flight_starts.schedule_of(call.conn, flight["id"])
    cron = call.text("cron") or ""
    try:
        operations.set_flight_schedule(call.conn, flight, cron, call.actor_id, call.via)
    except ScheduleError as e:
        raise ToolError("invalid", str(e)) from None
    paused = " It's still paused." if had and not had["enabled"] else ""
    return _flight_schedule_result(call, env, flight, f"MotherDuck runs it {_when(cron)}.{paused}")


def _toggle_flight_schedule(call: Call, enabled: bool) -> dict[str, Any]:
    env, flight = _flight(call)
    if flight_starts.schedule_of(call.conn, flight["id"]) is None:
        raise ToolError(
            "not_found", f"{flight['name']} has no schedule of its own. Set one with set_flight_schedule."
        )
    changed = operations.set_flight_schedule_enabled(call.conn, flight, enabled, call.actor_id, call.via)
    result = (
        (
            "Runs again: its cron is being set in MotherDuck."
            if enabled
            else "Paused: its cron is being cleared in MotherDuck."
        )
        if changed
        else ("It wasn't paused." if enabled else "It was already paused.")
    )
    return _flight_schedule_result(call, env, flight, result)


@tool(
    "pause_flight_schedule",
    "operate",
    "Pause a Flight's Schedule",
    "Pause a flight's own schedule, keeping it here and clearing its cron in MotherDuck. Jobs that run the flight go on.",
    {"project": PROJECT, "environment": ENVIRONMENT, "flight": FLIGHT},
    ("environment", "flight"),
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=True,
)
def pause_flight_schedule(call: Call) -> dict[str, Any]:
    return _toggle_flight_schedule(call, False)


@tool(
    "resume_flight_schedule",
    "operate",
    "Resume a Flight's Schedule",
    "Resume a flight's own schedule, setting its cron in MotherDuck again.",
    {"project": PROJECT, "environment": ENVIRONMENT, "flight": FLIGHT},
    ("environment", "flight"),
    read_only=False,
    destructive=True,
    idempotent=True,
    open_world=True,
)
def resume_flight_schedule(call: Call) -> dict[str, Any]:
    return _toggle_flight_schedule(call, True)


@tool(
    "delete_flight_schedule",
    "operate",
    "Delete a Flight's Schedule",
    "Delete a flight's own schedule, and its cron in MotherDuck with it. Jobs that run the flight go on.",
    {"project": PROJECT, "environment": ENVIRONMENT, "flight": FLIGHT},
    ("environment", "flight"),
    read_only=False,
    destructive=True,
    open_world=True,
)
def delete_flight_schedule(call: Call) -> dict[str, Any]:
    env, flight = _flight(call)
    gone = operations.delete_flight_schedule(call.conn, flight, call.actor_id, call.via)
    if gone is None:
        raise ToolError("not_found", f"{flight['name']} has no schedule of its own.")
    return _flight_schedule_result(call, env, flight, f"Deleted {_when(gone['cron'])}.")


# The docs' and the query scope's tools register themselves alongside these.
from duckbuild.api import docs_tools as _docs_tools  # noqa: E402, F401
from duckbuild.api import semantic_tools as _semantic_tools  # noqa: E402, F401
