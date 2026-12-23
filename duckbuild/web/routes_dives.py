"""An environment's dives: publishing them, deleting from MotherDuck the ones the repository dropped, and sharing the
databases they read."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import audit, dives, operations, reconcile, runs
from duckbuild.db import Conn
from duckbuild.web.context import Admin, NotFound, Operator
from duckbuild.web.routes_guides import publishing_environment

# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")


def environment_dives(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """The environment's dives by title, with the ones the repository dropped last."""
    return conn.execute(
        "select d.*, u.display_name as delete_requested_by_name from dives d"
        " left join users u on u.id = d.delete_requested_by"
        " where d.environment_id = %s order by d.missing_since nulls first, lower(d.title), d.path",
        (env_id,),
    ).fetchall()


@scoped.post("/{slug}/dives/publish")
def publish_dives(project: str, slug: str, ctx: Operator) -> Response:
    env = publishing_environment(ctx.conn, project, slug)
    assert ctx.user is not None
    run_id, _ = operations.publish_dives(ctx.conn, env["id"], "manual", ctx.user["id"])
    return RedirectResponse(runs.numbered(ctx.conn, run_id)["path"], status_code=303)


@scoped.post("/{slug}/dives/{dive_id}/delete")
def delete_dive(project: str, slug: str, dive_id: int, ctx: Admin) -> Response:
    """Delete a dive the repository no longer has from MotherDuck. A dive still in the repository would only be
    published again, so it can't be deleted here."""
    env = publishing_environment(ctx.conn, project, slug)
    dive = ctx.conn.execute(
        "select * from dives where id = %s and environment_id = %s and missing_since is not null",
        (dive_id, env["id"]),
    ).fetchone()
    if dive is None:
        raise NotFound()
    assert ctx.user is not None
    operations.delete_dive(ctx.conn, dive, ctx.user["id"])
    return RedirectResponse(f"{ctx.env_path(project, slug)}#dives", status_code=303)


# Sharing a database a dive reads. A dive shared beyond its owner that reads a database directly works only for the
# account that publishes it, so an admin can share the database in one step: a share is recorded on the environment
# that owns the database and created straight away. The dive's code stays the repository's: the page gives the line
# that reads the share, to commit.

ACTIVE = ("requested", "reading", "apply_requested", "applying")
# Shares a dive shared with the organization can read through.
OPEN = ("organization", "unrestricted")


def owner_of(conn: Conn, project_id: int, database: str) -> dict[str, Any] | None:
    """The environment in the project that owns a database, production first."""
    return conn.execute(
        "select e.* from environments e where e.project_id = %s"
        " and (%s in (e.target_database, e.raw_database) or exists (select 1 from environment_databases d"
        "      where d.environment_id = e.id and d.name = %s and d.removed_at is null))"
        " order by e.production desc, e.id limit 1",
        (project_id, database, database),
    ).fetchone()


def _open_share(conn: Conn, env_id: int, database: str) -> dict[str, Any] | None:
    return conn.execute(
        "select * from environment_shares where environment_id = %s and database_name = %s"
        " and removed_at is null and access = any(%s) order by name = %s desc, id limit 1",
        (env_id, database, list(OPEN), database),
    ).fetchone()


def share_states(conn: Conn, project_id: int, unshared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each database a dive reads directly, with what sharing it has come to: no environment owns it, not shared
    yet, being shared, couldn't be shared, or shared, with the line that reads the share."""
    out = []
    for u in unshared:
        owner = owner_of(conn, project_id, u["database"])
        share = _open_share(conn, owner["id"], u["database"]) if owner else None
        plan = (
            conn.execute(
                "select id, status, error, operations from reconcile_plans where share_id = %s"
                " order by id desc limit 1",
                (share["id"],),
            ).fetchone()
            if share
            else None
        )
        if owner is None:
            state = "no_owner"
        elif share is not None and share["url"]:
            state = "shared"
        elif plan is not None and plan["status"] in ACTIVE:
            state = "sharing"
        elif plan is not None and plan["status"] == "failed":
            state = "failed"
        else:
            state = "not_shared"
        error = None
        if plan is not None and state == "failed":
            error = plan["error"] or next(
                (o.get("error") for o in plan["operations"] or [] if o.get("outcome") == "failed"), None
            )
        out.append(
            {
                **u,
                "state": state,
                "owner": owner,
                "share": share,
                "error": error,
                "line": dives.resource_line(share["url"], u["alias"])
                if state == "shared" and share
                else None,
            }
        )
    return out


def _back(value: object, fallback: str) -> str:
    back = str(value or "")
    return back if back.startswith("/") and not back.startswith("//") else fallback


@scoped.post("/{slug}/dives/share")
async def share_database(project: str, slug: str, ctx: Admin) -> Response:
    """Share a database a dive reads as a database: record a share of it on the environment that owns it, open to
    the organization, and create it now. Only the share's create and grants are applied; the rest of the plan
    waits for a person as usual."""
    env = publishing_environment(ctx.conn, project, slug)
    form = await ctx.request.form()
    database = str(form.get("database") or "")
    back = _back(form.get("back"), f"/{project}/{slug}")
    owner = owner_of(ctx.conn, env["project_id"], database)
    if owner is None:
        raise NotFound()
    assert ctx.user is not None
    share = _open_share(ctx.conn, owner["id"], database)
    if share is None:
        taken = reconcile.claims(ctx.conn, [owner["connection_id"]])[owner["connection_id"]]["shares"]
        name = next(n for n in (database, f"{database}_share", f"{database}_dives") if n not in taken)
        share = ctx.conn.execute(
            "insert into environment_shares (environment_id, name, database_name, access, visibility, update_mode)"
            " values (%s, %s, %s, 'organization', 'discoverable', 'automatic') returning *",
            (owner["id"], name[:63], database),
        ).fetchone()
        assert share is not None
        audit.record(
            ctx.conn,
            ctx.user["id"],
            "environment.add_share",
            "environment",
            owner["id"],
            {"name": share["name"], "database": database, "access": "organization", "for_dive": env["slug"]},
        )
    plan_id = reconcile.request(ctx.conn, env["project_id"], "share", ctx.user["id"])
    if plan_id is not None:
        ctx.conn.execute("update reconcile_plans set share_id = %s where id = %s", (share["id"], plan_id))
        audit.record(
            ctx.conn, ctx.user["id"], "reconcile.share", "environment", owner["id"], {"share": share["name"]}
        )
    return RedirectResponse(back, status_code=303)
