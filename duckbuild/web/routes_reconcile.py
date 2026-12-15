"""Reconcile in the UI: what each environment owns in MotherDuck, and the plan that makes MotherDuck match it.

A check reads every connection the project's environments run as and shows the plan. Applying it is a separate,
confirmed step, and anything that drops or replaces a database or share has to be ticked on its own.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, Response
from psycopg import errors
from psycopg.types.json import Jsonb

from duckbuild import audit, reconcile
from duckbuild.runs import NOTIFY_CHANNEL
from duckbuild.web.context import Admin, Ctx, NotFound
from duckbuild.web.routes_environments import _load as load_environment

router = APIRouter(prefix="/projects/{project}/environments/reconcile")
# Editing what one environment owns, from its Databases tab: /<project>/<environment>/owned/...
scoped = APIRouter(prefix="/{project}/{slug}/owned")


def _page(project: str) -> str:
    return f"/projects/{project}/environments/reconcile"


# The plan


def _page_context(ctx: Ctx) -> dict[str, Any]:
    assert ctx.project is not None and ctx.project_id is not None
    envs = reconcile.load_environments(ctx.conn, ctx.project_id)
    plan = reconcile.latest_plan(ctx.conn, ctx.project_id)
    return {
        "plan": plan,
        "environments": envs,
        "env_names": {e["id"]: e["name"] for e in envs},
        "connections": sorted({e["connection_name"] for e in envs}),
        "in_progress": plan is not None and plan["status"] in reconcile.ACTIVE,
        "notice": ctx.request.query_params.get("notice"),
        "page": _page(ctx.project["slug"]),
    }


@router.get("")
def reconcile_page(project: str, ctx: Admin) -> Response:
    ctx.use_project(project)
    return ctx.render("environments/reconcile.html", **_page_context(ctx))


@router.get("/plan")
def plan_partial(project: str, ctx: Admin) -> Response:
    """The plan alone, which the page polls while the worker reads or applies it."""
    ctx.use_project(project)
    return ctx.render("environments/_plan.html", **_page_context(ctx))


@router.post("")
def check(project: str, ctx: Admin) -> Response:
    current = ctx.use_project(project)
    page = _page(project)
    assert ctx.user is not None
    if reconcile.request(ctx.conn, current["id"], "check", ctx.user["id"]) is None:
        return RedirectResponse(f"{page}?notice=busy", status_code=303)
    audit.record(ctx.conn, ctx.user["id"], "reconcile.check", "project", project)
    return RedirectResponse(page, status_code=303)


def _plan_for_update(ctx: Ctx, project: str, plan_id: int) -> dict[str, Any]:
    current = ctx.use_project(project)
    plan = ctx.conn.execute(
        "select *, read_at < now() - %s::interval as expired from reconcile_plans"
        " where id = %s and project_id = %s for update",
        (f"{reconcile.APPLY_WITHIN_MINUTES} minutes", plan_id, current["id"]),
    ).fetchone()
    if plan is None:
        raise NotFound()
    return plan


@router.post("/{plan_id}/apply")
async def apply(project: str, plan_id: int, ctx: Admin) -> Response:
    page = _page(project)
    form = await ctx.request.form()
    confirmed = {int(str(v)) for v in form.getlist("confirm") if str(v).isdigit()}
    plan = _plan_for_update(ctx, project, plan_id)
    if plan["status"] != "ready":
        return RedirectResponse(f"{page}?notice=stale", status_code=303)
    if plan["expired"]:
        return RedirectResponse(f"{page}?notice=expired", status_code=303)
    ops = plan["operations"]
    for o in ops:
        # A drop or a replace runs only when its own box was ticked; everything else in the plan runs.
        o["selected"] = not o.get("kept") and (not o["confirm"] or o["id"] in confirmed)
    chosen = [o["summary"] for o in ops if o["selected"]]
    if not chosen:
        return RedirectResponse(f"{page}?notice=nothing", status_code=303)
    assert ctx.user is not None
    ctx.conn.execute(
        "update reconcile_plans set status = 'apply_requested', applied_by = %s, applied_at = now(),"
        " operations = %s where id = %s",
        (ctx.user["id"], Jsonb(ops), plan_id),
    )
    ctx.conn.execute(f"notify {NOTIFY_CHANNEL}")
    audit.record(
        ctx.conn, ctx.user["id"], "reconcile.apply", "reconcile_plan", plan_id, {"operations": chosen}
    )
    return RedirectResponse(page, status_code=303)


@router.post("/{plan_id}/adopt")
def adopt(
    project: str,
    plan_id: int,
    ctx: Admin,
    finding: Annotated[int, Form()],
    environment_id: Annotated[int, Form()],
) -> Response:
    """Record something MotherDuck has that no environment did. Nothing in MotherDuck changes."""
    page = _page(project)
    plan = _plan_for_update(ctx, project, plan_id)
    findings = plan["findings"]
    if plan["status"] in reconcile.ACTIVE or not 0 <= finding < len(findings):
        return RedirectResponse(f"{page}?notice=stale", status_code=303)
    item = findings[finding]
    target = next((c for c in item.get("candidates", []) if c["id"] == environment_id), None)
    if (
        item["kind"] not in ("unrecorded_database", "unrecorded_share")
        or target is None
        or item.get("adopted")
    ):
        return RedirectResponse(f"{page}?notice=stale", status_code=303)
    try:
        with ctx.conn.transaction():
            if item["kind"] == "unrecorded_database":
                ctx.conn.execute(
                    "insert into environment_databases (environment_id, name) values (%s, %s)",
                    (environment_id, item["name"]),
                )
            elif reconcile.record_share(ctx.conn, environment_id, item["share"]) is None:
                raise errors.UniqueViolation()
    except errors.UniqueViolation:
        return RedirectResponse(f"{page}?notice=taken", status_code=303)
    item["adopted"] = target["name"]
    ctx.conn.execute("update reconcile_plans set findings = %s where id = %s", (Jsonb(findings), plan_id))
    assert ctx.user is not None
    kind = "database" if item["kind"] == "unrecorded_database" else "share"
    audit.record(
        ctx.conn,
        ctx.user["id"],
        f"reconcile.adopt_{kind}",
        "environment",
        environment_id,
        {"name": item["name"]},
    )
    return RedirectResponse(page, status_code=303)


@router.post("/{plan_id}/keep")
def keep(project: str, plan_id: int, ctx: Admin, operation: Annotated[int, Form()]) -> Response:
    """Keep what MotherDuck has in place of an operation that would change it, and record it so it isn't offered
    again: a table or view the dbt project no longer builds, a grant made by hand, or a share's settings."""
    page = _page(project)
    plan = _plan_for_update(ctx, project, plan_id)
    ops = plan["operations"]
    o = next((o for o in ops if o["id"] == operation), None)
    if (
        plan["status"] != "ready"
        or o is None
        or o.get("kept")
        or not (o["action"] == "drop_relation" or o.get("keepable"))
    ):
        return RedirectResponse(f"{page}?notice=stale", status_code=303)
    assert ctx.user is not None
    if o["action"] == "drop_relation":
        rel = o["relation"]
        ctx.conn.execute(
            "insert into kept_relations (environment_id, database_name, schema_name, name, kept_by)"
            " values (%s, %s, %s, %s, %s) on conflict do nothing",
            (
                o["environment_id"],
                rel["database"].lower(),
                rel["schema"].lower(),
                rel["name"].lower(),
                ctx.user["id"],
            ),
        )
        action, detail = (
            "reconcile.keep_relation",
            {"name": f"{rel['database']}.{rel['schema']}.{rel['name']}"},
        )
    else:
        share = ctx.conn.execute(
            "select * from environment_shares where id = %s and environment_id = %s and removed_at is null",
            (o["share_id"], o["environment_id"]),
        ).fetchone()
        if share is None:
            return RedirectResponse(f"{page}?notice=stale", status_code=303)
        if o["action"] == "revoke":
            ctx.conn.execute(
                "insert into share_grants (share_id, grantee_type, grantee) values (%s, %s, %s)"
                " on conflict do nothing",
                (share["id"], o["grantee_type"], o["grantee"]),
            )
            # A replace of the same share re-grants it too.
            for other in ops:
                if other["action"] == "replace_share" and other.get("share_id") == share["id"]:
                    other["statements"].append(
                        reconcile.grant_sql(share["name"], o["grantee_type"], o["grantee"])
                    )
            action = "reconcile.keep_grant"
            detail = {"share": share["name"], o["grantee_type"]: o["grantee"]}
        else:
            have = o["settings"]
            ctx.conn.execute(
                "update environment_shares set database_name = %s, access = %s, visibility = %s, update_mode = %s"
                " where id = %s",
                (have["database"], have["access"], have["visibility"], have["update"], share["id"]),
            )
            action = "reconcile.keep_share_settings"
            detail = {"name": share["name"], **have}
    o["kept"] = True
    ctx.conn.execute("update reconcile_plans set operations = %s where id = %s", (Jsonb(ops), plan_id))
    if o["action"] == "replace_share" and o["settings"]["access"] != share["access"]:
        # Whether the share has grants changes with its access, so the rest of the plan is out of date.
        reconcile.supersede(ctx.conn, plan["project_id"])
    audit.record(ctx.conn, ctx.user["id"], action, "environment", o["environment_id"], detail)
    return RedirectResponse(page, status_code=303)


# What an environment owns. Each change returns the panel, for htmx to swap in place, and makes any ready plan
# out of date, since it was computed from what was recorded before.


def _owned_partial(
    ctx: Ctx,
    env: dict[str, Any],
    error: str | None = None,
    form: dict[str, Any] | None = None,
    prompt: bool = False,
) -> Response:
    return ctx.render(
        "environments/_owned.html",
        reconcile_project=env["project_slug"] if prompt else None,
        env=env,
        owned=reconcile.owned(ctx.conn, env),
        error=error,
        form=form or {},
        status_code=422 if error else 200,
    )


def _changed(ctx: Ctx, env: dict[str, Any], action: str, detail: dict[str, Any]) -> Response:
    assert ctx.user is not None
    audit.record(ctx.conn, ctx.user["id"], action, "environment", env["slug"], detail)
    reconcile.supersede(ctx.conn, env["project_id"])
    return _owned_partial(ctx, env, prompt=True)


def _claimed_elsewhere(ctx: Ctx, env: dict[str, Any], kind: str, name: str) -> bool:
    """Whether another environment on the same connection already records a database or share by this name.

    Names are unique within a MotherDuck account, so two environments that run as one account can't both own it.
    """
    claim = reconcile.claims(ctx.conn, [env["connection_id"]])[env["connection_id"]]
    mine = {r["name"] for r in reconcile.owned(ctx.conn, env)[kind]}
    return name in claim[kind] and name not in mine


KEPT = "Duckbuild keeps this share for the environments that read from it. Change the database on the Environment tab instead."
KEPT_FOR_HISTORY = (
    "Duckbuild keeps this share for the environments that read run history. Change what they read instead."
)


def _share(ctx: Ctx, env: dict[str, Any], share_id: int) -> dict[str, Any]:
    share = ctx.conn.execute(
        "select * from environment_shares where id = %s and environment_id = %s", (share_id, env["id"])
    ).fetchone()
    if share is None:
        raise NotFound()
    return share


@scoped.post("/databases")
def add_database(project: str, slug: str, ctx: Admin, name: Annotated[str, Form()]) -> Response:
    env = load_environment(ctx.conn, project, slug)
    name = name.strip()
    form = {"database_name": name}
    if not reconcile.IDENTIFIER.match(name):
        return _owned_partial(ctx, env, "A database name: letters, digits and _.", form)
    if problem := reconcile.protected_problem(name):
        return _owned_partial(ctx, env, problem, form)
    if name == env["target_database"]:
        return _owned_partial(
            ctx, env, f"{name} is this environment's target database; it's owned already.", form
        )
    if _claimed_elsewhere(ctx, env, "databases", name):
        return _owned_partial(
            ctx, env, f"Another environment that runs as this connection records {name}.", form
        )
    row = ctx.conn.execute(
        "insert into environment_databases (environment_id, name) values (%s, %s)"
        " on conflict (environment_id, name) do update set removed_at = null returning id",
        (env["id"], name),
    ).fetchone()
    assert row is not None
    return _changed(ctx, env, "environment.add_database", {"name": name})


@scoped.post("/databases/{database_id}/remove")
def remove_database(project: str, slug: str, database_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    row = ctx.conn.execute(
        "update environment_databases set removed_at = now() where id = %s and environment_id = %s"
        " and removed_at is null returning name",
        (database_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    # Its shares go with it; each is dropped only when confirmed, like the database.
    ctx.conn.execute(
        "update environment_shares set removed_at = now()"
        " where environment_id = %s and database_name = %s and removed_at is null",
        (env["id"], row["name"]),
    )
    return _changed(ctx, env, "environment.remove_database", {"name": row["name"]})


@scoped.post("/databases/{database_id}/restore")
def restore_database(project: str, slug: str, database_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    row = ctx.conn.execute(
        "update environment_databases set removed_at = null where id = %s and environment_id = %s returning name",
        (database_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    return _changed(ctx, env, "environment.restore_database", {"name": row["name"]})


@scoped.post("/kept/{kept_id}/remove")
def stop_keeping(project: str, slug: str, kept_id: int, ctx: Admin) -> Response:
    """The next check offers to drop it again, if the dbt project still doesn't build it."""
    env = load_environment(ctx.conn, project, slug)
    row = ctx.conn.execute(
        "delete from kept_relations where id = %s and environment_id = %s"
        " returning database_name || '.' || schema_name || '.' || name as name",
        (kept_id, env["id"]),
    ).fetchone()
    if row is None:
        raise NotFound()
    return _changed(ctx, env, "environment.stop_keeping_relation", {"name": row["name"]})


def _share_settings(form: dict[str, str]) -> tuple[dict[str, str], str | None]:
    values = {k: (form.get(k) or "").strip() for k in ("access", "visibility", "update_mode")}
    return values, reconcile.settings_problem(values["access"], values["visibility"], values["update_mode"])


@scoped.post("/shares")
async def add_share(project: str, slug: str, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    form = {k: str(v) for k, v in (await ctx.request.form()).items()}
    values, problem = _share_settings(form)
    database = form.get("database", "").strip()
    # A share of a whole database is named after it unless it's given a name of its own.
    name = form.get("share_name", "").strip() or database
    shown = {**values, "share_name": name, "database": database}
    owned = reconcile.owned(ctx.conn, env)
    databases = reconcile.owned_databases({**env, **owned})
    if not reconcile.IDENTIFIER.match(name):
        return _owned_partial(ctx, env, "A share name: letters, digits and _.", shown)
    if database not in databases:
        return _owned_partial(ctx, env, "Choose one of this environment's databases to share.", shown)
    if problem:
        return _owned_partial(ctx, env, problem, shown)
    if _claimed_elsewhere(ctx, env, "shares", name):
        return _owned_partial(
            ctx, env, f"Another environment that runs as this connection records {name}.", shown
        )
    try:
        with ctx.conn.transaction():
            ctx.conn.execute(
                "insert into environment_shares (environment_id, name, database_name, access, visibility, update_mode)"
                " values (%s, %s, %s, %s, %s, %s)",
                (env["id"], name, database, values["access"], values["visibility"], values["update_mode"]),
            )
    except errors.UniqueViolation:
        return _owned_partial(ctx, env, f"This environment already has a share named {name}.", shown)
    return _changed(ctx, env, "environment.add_share", {"name": name, "database": database, **values})


@scoped.post("/shares/{share_id}")
async def update_share(project: str, slug: str, share_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    share = _share(ctx, env, share_id)
    if share["managed"]:
        return _owned_partial(ctx, env, KEPT_FOR_HISTORY if share["for_history"] else KEPT)
    values, problem = _share_settings({k: str(v) for k, v in (await ctx.request.form()).items()})
    if problem:
        return _owned_partial(ctx, env, f"{share['name']}: {problem}")
    granted = ctx.conn.execute(
        "select 1 from share_grants where share_id = %s limit 1", (share_id,)
    ).fetchone()
    if values["access"] != "restricted" and granted:
        return _owned_partial(
            ctx,
            env,
            f"{share['name']} has grants, which only a restricted share can have. Remove them first.",
        )
    ctx.conn.execute(
        "update environment_shares set access = %s, visibility = %s, update_mode = %s where id = %s",
        (values["access"], values["visibility"], values["update_mode"], share_id),
    )
    changed = {k: {"from": share[k], "to": v} for k, v in values.items() if share[k] != v}
    if not changed:
        return _owned_partial(ctx, env)
    return _changed(ctx, env, "environment.update_share", {"name": share["name"], **changed})


@scoped.post("/shares/{share_id}/remove")
def remove_share(project: str, slug: str, share_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    share = _share(ctx, env, share_id)
    if share["managed"]:
        return _owned_partial(ctx, env, KEPT_FOR_HISTORY if share["for_history"] else KEPT)
    ctx.conn.execute("update environment_shares set removed_at = now() where id = %s", (share_id,))
    return _changed(ctx, env, "environment.remove_share", {"name": share["name"]})


@scoped.post("/shares/{share_id}/restore")
def restore_share(project: str, slug: str, share_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    share = _share(ctx, env, share_id)
    removed_database = ctx.conn.execute(
        "select 1 from environment_databases where environment_id = %s and name = %s and removed_at is not null",
        (env["id"], share["database_name"]),
    ).fetchone()
    if removed_database:
        return _owned_partial(ctx, env, f"Restore the database {share['database_name']} first.")
    ctx.conn.execute("update environment_shares set removed_at = null where id = %s", (share_id,))
    return _changed(ctx, env, "environment.restore_share", {"name": share["name"]})


@scoped.post("/shares/{share_id}/grants")
def add_grant(
    project: str,
    slug: str,
    share_id: int,
    ctx: Admin,
    grantee_type: Annotated[str, Form()],
    grantee: Annotated[str, Form()],
) -> Response:
    env = load_environment(ctx.conn, project, slug)
    share = _share(ctx, env, share_id)
    grantee = grantee.strip()
    form = {"grant_share": share_id, "grantee_type": grantee_type, "grantee": grantee}
    if share["access"] != "restricted":
        return _owned_partial(ctx, env, "Only a restricted share is granted to people and roles.", form)
    if grantee_type not in reconcile.GRANTEE_TYPES:
        return _owned_partial(ctx, env, "Grant to a user or a role.", form)
    if not reconcile.GRANTEE.match(grantee):
        return _owned_partial(ctx, env, "A MotherDuck user or role name.", form)
    row = ctx.conn.execute(
        "insert into share_grants (share_id, grantee_type, grantee) values (%s, %s, %s)"
        " on conflict do nothing returning id",
        (share_id, grantee_type, grantee),
    ).fetchone()
    if row is None:
        return _owned_partial(
            ctx, env, f"{share['name']} is already granted to {grantee_type} {grantee}.", form
        )
    return _changed(ctx, env, "environment.grant", {"share": share["name"], grantee_type: grantee})


@scoped.post("/shares/{share_id}/grants/{grant_id}/delete")
def remove_grant(project: str, slug: str, share_id: int, grant_id: int, ctx: Admin) -> Response:
    env = load_environment(ctx.conn, project, slug)
    share = _share(ctx, env, share_id)
    row = ctx.conn.execute(
        "delete from share_grants where id = %s and share_id = %s returning grantee_type, grantee",
        (grant_id, share_id),
    ).fetchone()
    if row is None:
        raise NotFound()
    return _changed(
        ctx, env, "environment.revoke", {"share": share["name"], row["grantee_type"]: row["grantee"]}
    )
