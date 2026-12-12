"""A project's settings as a file: export one, and import it as a new project, here or on another instance.

The file holds the project, its environments with their source databases, flight config, owned databases, shares and grants, their
jobs with schedules and blackout windows, alert recipients for the project, its environments and jobs, its local development
targets and developers, the semantic layer's settings, the environment run history is copied as, and the connections they use. It never holds a token:
a connection the importing instance doesn't have is added without one, and someone sets it there.

An import is a one-off copy, checked as strictly as the forms check the same settings. Nothing reads a file again,
and nothing changes in MotherDuck until a person applies a reconcile plan.
"""

import json
from datetime import UTC, datetime, time
from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from duckbuild import (
    audit,
    connections,
    history,
    ingest,
    local,
    reconcile,
    schedules,
    semantic,
    steps,
)
from duckbuild.db import Conn
from duckbuild.schedules import DAY_SETS, ScheduleError
from duckbuild.web import routes_environments as environments
from duckbuild.web import routes_local
from duckbuild.web.routes_admin import EMAIL
from duckbuild.web.routes_projects import PROJECT_FIELDS, validate_project

# 2 since flights, guides and dives are shipped by job steps, and local development is the project's.
FORMAT = 2
MAX_BYTES = 2 * 1024 * 1024
ENVIRONMENT_FIELDS = environments.FIELDS
JOB_FIELDS = (
    "name",
    "steps",
    "enabled",
    "schedules_paused",
    "on_pull_request",
    "pr_isolation",
    "diff_samples",
    "diff_skip_time_columns",
    "on_merges_and_releases",
    "landed_only",
    "other_sources",
)


class NotImportable(ValueError):
    """Why a file can't be imported: every problem found, so they can all be fixed at once."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# Export


def export(conn: Conn, project_id: int) -> dict[str, Any]:
    project = conn.execute(
        f"select {', '.join(PROJECT_FIELDS)} from projects where id = %s", (project_id,)
    ).fetchone()
    assert project is not None
    envs = conn.execute(
        "select e.*, e.ref_kind::text as ref_kind, c.name as connection_name"
        " from environments e join connections c on c.id = e.connection_id"
        " where e.project_id = %s order by e.production desc, e.slug",
        (project_id,),
    ).fetchall()
    slugs = {e["id"]: e["slug"] for e in envs}
    layer = semantic.settings_for(conn, project_id)
    history_environment = conn.execute(
        "select e.slug from projects p join environments e on e.id = p.history_environment_id where p.id = %s",
        (project_id,),
    ).fetchone()
    used = sorted(
        {e["connection_id"] for e in envs} | ({layer["semantic_connection_id"]} if layer["on"] else set())
    )
    return {
        "duckbuild": FORMAT,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "project": dict(project),
        "alert_recipients": _recipients(conn, "project_id", project_id),
        "connections": conn.execute(
            "select name, organization, username from connections where id = any(%s) order by name",
            (used,),
        ).fetchall(),
        "environments": [_export_environment(conn, e, slugs) for e in envs],
        "local_development": _export_local(conn, project_id),
        "semantic_layer": {
            "environment": layer["environment_slug"],
            "connection": layer["connection_name"],
            "tables": layer["semantic_tables"],
        }
        if layer["on"]
        else None,
        "run_history": {"environment": history_environment["slug"]} if history_environment else None,
    }


def _export_local(conn: Conn, project_id: int) -> dict[str, Any] | None:
    found = local.settings(conn, project_id)
    if not found["targets"]:
        return None
    return {
        "profile_name": found["profile_name"],
        "threads": found["threads"],
        "targets": local.describe_targets(conn, project_id),
        "developers": [
            {"type": d["grantee_type"], "grantee": d["grantee"]} for d in ingest.developers(conn, project_id)
        ],
    }


def _export_environment(conn: Conn, env: dict[str, Any], slugs: dict[int, str]) -> dict[str, Any]:
    out: dict[str, Any] = {k: env[k] for k in ENVIRONMENT_FIELDS}
    out["production"] = env["production"]
    out["for_viewers"] = env["for_viewers"]
    out["github_deployments"] = env["github_deployments"]
    out["connection"] = env["connection_name"]
    out["source_databases"] = local.describe_sources(conn, env["project_id"], ingest.sources(conn, env["id"]))
    if env["raw_database"]:
        out["deploy_without_snapshot"] = env["deploy_without_snapshot"]
        out["flight_config"] = conn.execute(
            "select name, value from environment_flight_config where environment_id = %s order by name",
            (env["id"],),
        ).fetchall()
    # What's waiting on a person to confirm its drop isn't something the copy should keep.
    out["databases"] = [
        r["name"]
        for r in conn.execute(
            "select name from environment_databases where environment_id = %s and removed_at is null order by name",
            (env["id"],),
        )
    ]
    out["shares"] = [
        {
            **{k: s[k] for k in ("name", "database_name", "access", "visibility", "update_mode", "managed")},
            "grants": [
                {"type": g["grantee_type"], "grantee": g["grantee"]}
                for g in conn.execute(
                    "select grantee_type, grantee from share_grants where share_id = %s order by grantee_type, grantee",
                    (s["id"],),
                )
            ],
        }
        for s in conn.execute(
            # The semantic layer's and run history's shares follow from settings, so they aren't exported.
            "select * from environment_shares where environment_id = %s and removed_at is null"
            " and not for_semantic and not for_history order by name",
            (env["id"],),
        )
    ]
    out["alert_recipients"] = _recipients(conn, "environment_id", env["id"])
    out["jobs"] = [
        {
            **{k: j[k] for k in JOB_FIELDS},
            "steps": steps.lines(j["steps"]),
            "defer_to": slugs.get(j["defer_environment_id"]),
            "schedules": conn.execute(
                "select cron, timezone, enabled from job_schedules where job_id = %s order by id", (j["id"],)
            ).fetchall(),
            "blackouts": [
                {
                    **b,
                    "starts_at": b["starts_at"].isoformat("minutes"),
                    "ends_at": b["ends_at"].isoformat("minutes"),
                }
                for b in conn.execute(
                    "select timezone, days::text as days, starts_at, ends_at from job_blackouts"
                    " where job_id = %s order by starts_at",
                    (j["id"],),
                )
            ],
            "alert_recipients": _recipients(conn, "job_id", j["id"]),
        }
        for j in conn.execute("select * from jobs where environment_id = %s order by name", (env["id"],))
    ]
    return out


def _recipients(conn: Conn, column: str, row_id: int) -> list[str]:
    return [
        r["email"]
        for r in conn.execute(
            sql.SQL("select email from alert_recipients where {} = %s order by lower(email)").format(
                sql.Identifier(column)
            ),
            (row_id,),
        )
    ]


# Import


def parse(data: bytes) -> dict[str, Any]:
    if len(data) > MAX_BYTES:
        raise NotImportable(["The file is too large to be a project export."])
    try:
        doc = json.loads(data)
    except UnicodeDecodeError, json.JSONDecodeError:
        raise NotImportable(["The file isn't a Duckbuild project export: it isn't JSON."]) from None
    if not isinstance(doc, dict) or "duckbuild" not in doc:
        raise NotImportable(["The file isn't a Duckbuild project export."])
    if doc["duckbuild"] != FORMAT:
        raise NotImportable(
            [f"The file is in export format {doc['duckbuild']!r}; this version reads {FORMAT}."]
        )
    return doc


class _Checker:
    """Reads the file's parts, noting each problem with where it is instead of stopping at the first."""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def problem(self, where: str, message: str) -> None:
        self.problems.append(f"{where}: {message}" if where else message)

    def obj(self, value: Any, where: str) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        self.problem(where, "expected an object.")
        return {}

    def items(self, parent: dict[str, Any], key: str, where: str) -> list[Any]:
        value = parent.get(key, [])
        if isinstance(value, list):
            return value
        self.problem(where, f"{key} should be a list.")
        return []

    def text(self, value: Any) -> str:
        return "" if value is None else str(value)


def plan_import(conn: Conn, doc: dict[str, Any], slug: str = "", name: str = "") -> dict[str, Any]:
    """Check a parsed file against this instance and work out what importing it makes. Raises NotImportable."""
    check = _Checker()
    source = check.obj(doc.get("project"), "Project")
    project_form = {k: check.text(source.get(k)) for k in PROJECT_FIELDS}
    project_form.update({k: v for k, v in (("slug", slug.strip()), ("name", name.strip())) if v})
    project, errs = validate_project(project_form)
    for field, message in errs.items():
        check.problem(f"Project {field.replace('_', ' ')}", message)
    if not errs and conn.execute("select 1 from projects where slug = %s", (project["slug"],)).fetchone():
        check.problem(
            "", f"A project with the slug {project['slug']} already exists. Import it under another slug."
        )

    # Connections are matched by name. One that's here already is used as it is, so long as it's the same account.
    wanted: dict[str, dict[str, Any]] = {}
    for i, raw in enumerate(check.items(doc, "connections", "Connections")):
        c = check.obj(raw, f"Connection {i + 1}")
        values, errs = connections.validate({k: check.text(c.get(k)) for k in connections.FIELDS})
        where = f"Connection {values['name'] or i + 1}"
        for field, message in errs.items():
            check.problem(where, f"{field.replace('_', ' ')}: {message}")
        if not errs:
            wanted[values["name"]] = values
    existing = {
        r["name"]: r
        for r in conn.execute(
            "select id, name, username, token_secret_id is not null as has_token from connections"
            " where name = any(%s)",
            (list(wanted),),
        )
    }
    for cname, values in wanted.items():
        if cname in existing and existing[cname]["username"] != values["username"]:
            check.problem(
                f"Connection {cname}",
                f"this instance has a connection of that name for {existing[cname]['username']},"
                f" not {values['username']}. Rename one of them first.",
            )

    envs: list[dict[str, Any]] = []
    for i, raw in enumerate(check.items(doc, "environments", "Environments")):
        envs.append(_check_environment(conn, check, check.obj(raw, f"Environment {i + 1}"), i, wanted))
    slugs = [e["values"]["slug"] for e in envs]
    for s in {s for s in slugs if slugs.count(s) > 1}:
        check.problem(f"Environment {s}", "another environment in the file has this slug.")
    by_slug = {e["values"]["slug"]: e for e in envs}
    for env in envs:
        _resolve_references(conn, check, env, by_slug, source.get("slug"))

    developing = _check_local(check, doc)
    if developing:
        named = [(f"target {t['name']}", s) for t in developing["targets"] for s in t["sources"]]
        developing["warning"] = _resolve_sources(
            conn, check, ingest.LOCAL, named, by_slug, source.get("slug")
        )

    layer = None
    if doc.get("semantic_layer") is not None:
        raw = check.obj(doc.get("semantic_layer"), "Semantic layer")
        layer = {k: check.text(raw.get(k)) for k in ("environment", "connection", "tables")}
        env = by_slug.get(layer["environment"])
        if env is None or not env["values"]["target_database"]:
            check.problem(
                "Semantic layer",
                f"its environment {layer['environment'] or '(none)'} isn't one in the file with a target database.",
            )
        if layer["connection"] not in wanted:
            check.problem(
                "Semantic layer",
                f"its connection {layer['connection'] or '(none)'} isn't among the file's connections.",
            )
        if layer["tables"] not in semantic.TABLES:
            check.problem("Semantic layer", "its tables should be all or semantic_models.")

    run_history = None
    if doc.get("run_history") is not None:
        raw = check.obj(doc.get("run_history"), "Run history")
        run_history = {"environment": check.text(raw.get("environment"))}
        env = by_slug.get(run_history["environment"])
        if env is None:
            check.problem(
                "Run history",
                f"its environment {run_history['environment'] or '(none)'} isn't in the file.",
            )

    recipients = _check_recipients(check, doc, "Project")

    if check.problems:
        raise NotImportable(check.problems)
    return {
        "project": project,
        "recipients": recipients,
        "connections": [
            {**values, "existing": existing.get(cname)} for cname, values in sorted(wanted.items())
        ],
        "environments": envs,
        "local_development": developing,
        "semantic_layer": layer,
        "run_history": run_history,
    }


def _check_environment(
    conn: Conn, check: _Checker, e: dict[str, Any], index: int, wanted: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    where = f"Environment {e.get('slug') or index + 1}"
    values, errs = environments.validate(
        {
            **{k: check.text(e.get(k)) for k in ENVIRONMENT_FIELDS},
            "production": "on" if e.get("production") is True else "",
            "for_viewers": "on" if e.get("for_viewers") is True else "",
            # On unless the file says otherwise, as for a new environment; older exports don't have it.
            "github_deployments": "" if e.get("github_deployments") is False else "on",
            "deploy_without_snapshot": "on" if e.get("deploy_without_snapshot") is True else "",
        }
    )
    for field, message in errs.items():
        check.problem(where, f"{field.replace('_', ' ')}: {message}")
    connection = check.text(e.get("connection"))
    if connection not in wanted:
        check.problem(where, f"its connection {connection or '(none)'} isn't among the file's connections.")

    sources = local.parse_sources(
        [check.obj(x, f"{where}, source") for x in check.items(e, "source_databases", where)]
    )
    if any(x["reads"] == "file" for x in sources):
        check.problem(where, "only local development targets read local files.")
    for message in environments.check_sources("It", sources, lambda x: None, values["source_name"]):
        check.problem(where, message)

    flight_config = []
    for c in check.items(e, "flight_config", where) if values["raw_database"] else []:
        c = check.obj(c, f"{where}, flight config")
        name, value = check.text(c.get("name")).strip(), check.text(c.get("value"))
        if not environments.CONFIG_NAME.match(name) or len(value) > 4000:
            check.problem(
                where, f"flight config {name or '(no name)'} needs a name of letters, digits and _."
            )
        flight_config.append({"name": name, "value": value})
    if len({c["name"] for c in flight_config}) != len(flight_config):
        check.problem(where, "two flight config settings share a name.")

    databases = [check.text(d).strip() for d in check.items(e, "databases", where)]
    for d in databases:
        if not reconcile.IDENTIFIER.match(d):
            check.problem(where, f"{d or '(blank)'} isn't a database name.")
        elif problem := reconcile.protected_problem(d):
            check.problem(where, problem)
    if len(set(databases)) != len(databases):
        check.problem(where, "a database is listed twice.")
    shares = []
    for s in check.items(e, "shares", where):
        s = check.obj(s, f"{where}, share")
        share = {
            "name": check.text(s.get("name")).strip(),
            "database_name": check.text(s.get("database_name")).strip(),
            "access": check.text(s.get("access") or "restricted"),
            # Discoverable unless set, or unless anyone with the link can attach it, which MotherDuck keeps hidden.
            "visibility": check.text(
                s.get("visibility") or ("hidden" if s.get("access") == "unrestricted" else "discoverable")
            ),
            "update_mode": check.text(s.get("update_mode") or "automatic"),
            "managed": bool(s.get("managed")),
            "grants": [],
        }
        label = f"{where}, share {share['name'] or '(no name)'}"
        if not reconcile.IDENTIFIER.match(share["name"]):
            check.problem(label, "isn't a valid share name.")
        if share["database_name"] not in {values["target_database"], values["raw_database"], *databases}:
            check.problem(label, "is made from a database this environment doesn't own.")
        if problem := reconcile.settings_problem(share["access"], share["visibility"], share["update_mode"]):
            check.problem(label, problem)
        if share["managed"] and not values["raw_database"] == share["database_name"] == share["name"]:
            check.problem(label, "the share an environment keeps for its readers is of its raw database.")
        for g in check.items(s, "grants", label):
            g = check.obj(g, f"{label}, grant")
            grant = {"type": check.text(g.get("type")), "grantee": check.text(g.get("grantee")).strip()}
            if grant["type"] not in reconcile.GRANTEE_TYPES or not reconcile.GRANTEE.match(grant["grantee"]):
                check.problem(label, f"grant to {grant['grantee'] or '(nobody)'} needs a user or role name.")
            share["grants"].append(grant)
        shares.append(share)
    if len({s["name"] for s in shares}) != len(shares):
        check.problem(where, "two shares have the same name.")

    jobs = []
    for j in check.items(e, "jobs", where):
        job = _check_job(check, check.obj(j, f"{where}, job"), where)
        if problem := steps.problem(job["values"]["steps"], values):
            check.problem(f"{where}, job {job['values']['name']}", problem)
        jobs.append(job)
    names = [j["values"]["name"] for j in jobs]
    if len(set(names)) != len(names):
        check.problem(where, "two jobs have the same name.")

    return {
        "values": values,
        "connection": connection,
        "sources": sources,
        "databases": databases,
        "flight_config": flight_config,
        "shares": shares,
        "recipients": _check_recipients(check, e, where),
        "jobs": jobs,
    }


def _check_local(check: _Checker, doc: dict[str, Any]) -> dict[str, Any] | None:
    """The project's local development settings, if the file has any."""
    where = ingest.LOCAL
    if doc.get("local_development") is None:
        return None
    raw = check.obj(doc.get("local_development"), where)
    values, errs = routes_local.validate(raw)
    for field, message in errs.items():
        check.problem(where, f"{field}: {message}")
    targets = []
    for t in check.items(raw, "targets", where):
        t = check.obj(t, f"{where}, target")
        sources = [check.obj(s, f"{where}, source") for s in check.items(t, "source_databases", where)]
        targets.append(local.parse_target({**t, "source_databases": sources}))
    for message in routes_local.check_targets(targets):
        check.problem(where, message)
    developers = []
    for d in check.items(raw, "developers", where):
        d = check.obj(d, f"{where}, developer")
        dev = {"type": check.text(d.get("type")), "grantee": check.text(d.get("grantee")).strip()}
        if dev["type"] not in reconcile.GRANTEE_TYPES or not reconcile.GRANTEE.match(dev["grantee"]):
            check.problem(where, f"developer {dev['grantee'] or '(nobody)'} needs a user or role name.")
        elif dev not in developers:
            developers.append(dev)
    return {**values, "targets": targets, "developers": developers}


def _check_job(check: _Checker, j: dict[str, Any], env_where: str) -> dict[str, Any]:
    name = check.text(j.get("name")).strip()
    where = f"{env_where}, job {name or '(no name)'}"
    if not 1 <= len(name) <= 80:
        check.problem(where, "its name should be between 1 and 80 characters.")
    raw_steps = check.items(j, "steps", where)
    job_steps, step_errors = steps.parse_all([check.text(s) for s in raw_steps])
    if not job_steps:
        check.problem(where, "it has no steps.")
    for position, message in step_errors.items():
        check.problem(where, f"step {position + 1}: {message}")
    values = {
        "name": name,
        "steps": job_steps,
        "enabled": j.get("enabled", True) is True,
        "schedules_paused": j.get("schedules_paused") is True,
        "on_pull_request": j.get("on_pull_request") is True,
        "pr_isolation": "schema" if j.get("pr_isolation") == "schema" else "database",
        "diff_samples": j["diff_samples"]
        if isinstance(j.get("diff_samples"), int) and 0 <= j["diff_samples"] <= 100
        else 20,
        "diff_skip_time_columns": j.get("diff_skip_time_columns", True) is True,
        "on_merges_and_releases": j.get("on_merges_and_releases") is True,
        "landed_only": j.get("landed_only") is True,
        "other_sources": j.get("other_sources", True) is True,
    }
    if values["on_pull_request"] and values["on_merges_and_releases"]:
        check.problem(where, "it starts more than one way; a job runs on pull requests or on merges.")
    if values["on_pull_request"] and not step_errors and (why := steps.pull_request_problem(job_steps)):
        check.problem(where, why)
    if values["landed_only"] and (values["on_pull_request"] or values["on_merges_and_releases"]):
        check.problem(where, "only a scheduled job can build only what landed.")
    found = []
    for s in check.items(j, "schedules", where):
        s = check.obj(s, f"{where}, schedule")
        try:
            cron = schedules.validate_cron(check.text(s.get("cron")))
            timezone = check.text(s.get("timezone") or "UTC")
            schedules.zone(timezone)
        except ScheduleError as err:
            check.problem(where, f"schedule {s.get('cron')!r}: {err}")
            continue
        found.append({"cron": cron, "timezone": timezone, "enabled": s.get("enabled", True) is True})
    if found and (values["on_pull_request"] or values["on_merges_and_releases"]):
        check.problem(
            where, "it runs on pull requests or merges, which start it from git, so it can't have schedules."
        )
    blackouts = []
    for b in check.items(j, "blackouts", where):
        b = check.obj(b, f"{where}, blackout")
        try:
            start, end = (
                time.fromisoformat(check.text(b.get("starts_at"))),
                time.fromisoformat(check.text(b.get("ends_at"))),
            )
            timezone = check.text(b.get("timezone") or "UTC")
            schedules.zone(timezone)
        except ValueError as err:
            check.problem(
                where,
                f"blackout window: {err if isinstance(err, ScheduleError) else 'times look like 22:00'}.",
            )
            continue
        days = check.text(b.get("days") or "every_day")
        if start == end or days not in DAY_SETS:
            check.problem(where, "a blackout window needs different start and end times, and a set of days.")
            continue
        blackouts.append({"timezone": timezone, "days": days, "starts_at": start, "ends_at": end})
    return {
        "values": values,
        "defer_to": j.get("defer_to"),
        "schedules": found,
        "blackouts": blackouts,
        "recipients": _check_recipients(check, j, where),
    }


def _check_recipients(check: _Checker, parent: dict[str, Any], where: str) -> list[str]:
    out: list[str] = []
    for r in check.items(parent, "alert_recipients", where):
        email = check.text(r).strip()
        if not EMAIL.match(email):
            check.problem(where, f"{email or '(blank)'} isn't an email address.")
        elif email.lower() not in {o.lower() for o in out}:
            out.append(email)
    return out


def _resolve_references(
    conn: Conn, check: _Checker, env: dict[str, Any], by_slug: dict[str, Any], exported_slug: Any
) -> None:
    """Point defer and reads-from at environments by slug: in the file, or for reads-from, in another project here."""
    where = f"Environment {env['values']['slug']}"
    for job in env["jobs"]:
        target = job["defer_to"]
        if target is None:
            continue
        if target not in by_slug or not by_slug[target]["values"]["target_database"]:
            check.problem(
                where,
                f"job {job['values']['name']} defers to {target}, which isn't an environment in the file with a target database.",
            )
    env["warning"] = _resolve_sources(
        conn, check, env["values"]["name"], [("it", s) for s in env["sources"]], by_slug, exported_slug
    )


def _resolve_sources(
    conn: Conn,
    check: _Checker,
    where: str,
    named: list[tuple[str, dict[str, Any]]],
    by_slug: dict[str, Any],
    exported_slug: Any,
) -> str | None:
    """Point each source database that's raw data at its environment. Returns what to tell people was left out."""
    warning = None
    for who, s in named:
        if not s["flights"]:
            continue
        project, _, slug = s["flights"].rpartition("/")
        if project in ("", exported_slug):
            if slug not in by_slug or not by_slug[slug]["values"]["raw_database"]:
                check.problem(
                    where, f"{who} reads {slug}, which isn't an environment in the file with raw data."
                )
            s["reads_slug"] = slug
        elif row := _flights_elsewhere(conn, project, slug):
            s["reads_from_id"] = row["id"]
        else:
            s["missing"] = True
            warning = f"{where}: {who} read from {s['flights']}, which isn't here, so it was left out."
    return warning


def _flights_elsewhere(conn: Conn, project: str, slug: str) -> dict[str, Any] | None:
    return conn.execute(
        "select e.id from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.raw_database is not null",
        (project, slug),
    ).fetchone()


def apply_import(
    conn: Conn, settings, user_id: int, plan: dict[str, Any], via: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Make what `plan_import` worked out, in one transaction. Returns the project and what needs a person. `via`
    says how it arrived for the audit log, when that wasn't the UI."""
    with conn.transaction():
        values = plan["project"]
        project = conn.execute(
            f"insert into projects ({', '.join(PROJECT_FIELDS)})"
            f" values ({', '.join(['%s'] * len(PROJECT_FIELDS))}) returning *",
            [values[k] for k in PROJECT_FIELDS],
        ).fetchone()
        assert project is not None
        _add_recipients(conn, "project_id", project["id"], plan["recipients"])
        connection_ids, added = {}, []
        for c in plan["connections"]:
            if c["existing"]:
                connection_ids[c["name"]] = c["existing"]["id"]
                continue
            row = connections.create(conn, settings, user_id, c, "")
            assert row is not None
            connection_ids[c["name"]] = row["id"]
            added.append(row)

        env_ids: dict[str, int] = {}
        marked = False
        for env in plan["environments"]:
            v = env["values"]
            # A project has one production: a file that marks several gets the first.
            v["production"], marked = v["production"] and not marked, marked or v["production"]
            columns = (
                *environments.FIELDS,
                "production",
                "for_viewers",
                "github_deployments",
                "deploy_without_snapshot",
                "project_id",
                "connection_id",
            )
            row = conn.execute(
                f"insert into environments ({', '.join(columns)}) values ({', '.join(['%s'] * len(columns))})"
                " returning *",
                [
                    *(v[k] for k in environments.FIELDS),
                    v["production"],
                    v["for_viewers"],
                    v["github_deployments"],
                    v["deploy_without_snapshot"],
                    project["id"],
                    connection_ids[env["connection"]],
                ],
            ).fetchone()
            assert row is not None
            env["row"] = row
            env_ids[v["slug"]] = row["id"]
        for env in plan["environments"]:
            _fill_environment(conn, env, env_ids)
        developing = plan.get("local_development")
        if developing:
            for t in developing["targets"]:
                t["sources"] = _found_sources(t["sources"], env_ids)
            local.save_targets(conn, project["id"], developing["targets"])
            conn.execute(
                "update projects set dbt_profile = %s, local_threads = %s where id = %s",
                (developing["profile_name"], developing["threads"], project["id"]),
            )
            for d in developing["developers"]:
                conn.execute(
                    "insert into local_developers (project_id, grantee_type, grantee) values (%s, %s, %s)",
                    (project["id"], d["type"], d["grantee"]),
                )
        if layer := plan.get("semantic_layer"):
            conn.execute(
                "update projects set semantic_environment_id = %s, semantic_connection_id = %s, semantic_tables = %s"
                " where id = %s",
                (
                    env_ids[layer["environment"]],
                    connection_ids[layer["connection"]],
                    layer["tables"],
                    project["id"],
                ),
            )
            semantic.ensure_share(conn, project["id"])
        if run_history := plan.get("run_history"):
            conn.execute(
                "update projects set history_environment_id = %s where id = %s",
                (env_ids[run_history["environment"]], project["id"]),
            )
            history.ensure_shares(conn, project["id"])

        others = {
            p["project_id"]
            for p in conn.execute(
                "select f.project_id from environments e join environment_sources s on s.environment_id = e.id"
                " join environments f on f.id = s.reads_from_id"
                " where e.project_id = %(id)s and f.project_id <> %(id)s"
                " union select f.project_id from local_targets t join local_target_sources s on s.target_id = t.id"
                " join environments f on f.id = s.reads_from_id"
                " where t.project_id = %(id)s and f.project_id <> %(id)s",
                {"id": project["id"]},
            )
        }
        for other in others:
            reconcile.supersede(conn, other)
        warnings = [e["warning"] for e in plan["environments"] if e["warning"]]
        if developing and developing["warning"]:
            warnings.append(developing["warning"])
        audit.record(
            conn,
            user_id,
            "project.import",
            "project",
            project["slug"],
            {
                "environments": list(env_ids),
                "jobs": sum(len(e["jobs"]) for e in plan["environments"]),
                "connections_added": [c["name"] for c in added],
                "connections_reused": [c["name"] for c in plan["connections"] if c["existing"]],
                **(via or {}),
            },
        )
    return {"project": project, "added": added, "warnings": warnings}


def _found_sources(sources: list[dict[str, Any]], env_ids: dict[str, int]) -> list[dict[str, Any]]:
    """Source databases with the imported environments' ids. Another project's environment that isn't here is left
    out."""
    for s in sources:
        if s.get("reads_slug"):
            s["reads_from_id"] = env_ids[s["reads_slug"]]
    return [s for s in sources if not s.get("missing")]


def _fill_environment(conn: Conn, env: dict[str, Any], env_ids: dict[str, int]) -> None:
    row = env["row"]
    if sources := _found_sources(env["sources"], env_ids):
        ingest.save_sources(conn, row["id"], sources)
    for c in env["flight_config"]:
        conn.execute(
            "insert into environment_flight_config (environment_id, name, value) values (%s, %s, %s)",
            (row["id"], c["name"], c["value"]),
        )
    for name in env["databases"]:
        conn.execute(
            "insert into environment_databases (environment_id, name) values (%s, %s)", (row["id"], name)
        )
    ingest.ensure_managed_share(conn, row)
    for s in env["shares"]:
        share = conn.execute(
            "insert into environment_shares (environment_id, name, database_name, access, visibility, update_mode,"
            " managed) values (%s, %s, %s, %s, %s, %s, %s)"
            " on conflict (environment_id, name) do update set access = excluded.access,"
            " visibility = excluded.visibility, update_mode = excluded.update_mode"
            " returning id",
            (
                row["id"],
                s["name"],
                s["database_name"],
                s["access"],
                s["visibility"],
                s["update_mode"],
                s["managed"],
            ),
        ).fetchone()
        assert share is not None
        for g in s["grants"]:
            conn.execute(
                "insert into share_grants (share_id, grantee_type, grantee) values (%s, %s, %s)"
                " on conflict do nothing",
                (share["id"], g["type"], g["grantee"]),
            )
    _add_recipients(conn, "environment_id", row["id"], env["recipients"])
    now = datetime.now(UTC)
    for job in env["jobs"]:
        v = job["values"]
        created = conn.execute(
            "insert into jobs (environment_id, name, steps, defer_environment_id, enabled, schedules_paused,"
            " on_pull_request, pr_isolation, diff_samples, diff_skip_time_columns, on_merges_and_releases,"
            " landed_only, other_sources)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
            (
                row["id"],
                v["name"],
                Jsonb([steps.record(line) for line in v["steps"]]),
                env_ids.get(job["defer_to"]) if job["defer_to"] else None,
                v["enabled"],
                v["schedules_paused"],
                v["on_pull_request"],
                v["pr_isolation"],
                v["diff_samples"],
                v["diff_skip_time_columns"],
                v["on_merges_and_releases"],
                v["landed_only"],
                v["other_sources"],
            ),
        ).fetchone()
        assert created is not None
        for s in job["schedules"]:
            running = s["enabled"] and not v["schedules_paused"]
            conn.execute(
                "insert into job_schedules (job_id, cron, timezone, enabled, next_run_at) values (%s, %s, %s, %s, %s)",
                (
                    created["id"],
                    s["cron"],
                    s["timezone"],
                    s["enabled"],
                    schedules.next_run(s["cron"], s["timezone"], now) if running else None,
                ),
            )
        for b in job["blackouts"]:
            conn.execute(
                "insert into job_blackouts (job_id, timezone, days, starts_at, ends_at) values (%s, %s, %s, %s, %s)",
                (created["id"], b["timezone"], b["days"], b["starts_at"], b["ends_at"]),
            )
        _add_recipients(conn, "job_id", created["id"], job["recipients"])


def _add_recipients(conn: Conn, column: str, row_id: int, emails: list[str]) -> None:
    for email in emails:
        conn.execute(
            sql.SQL("insert into alert_recipients ({}, email) values (%s, %s)").format(
                sql.Identifier(column)
            ),
            (row_id, email),
        )
