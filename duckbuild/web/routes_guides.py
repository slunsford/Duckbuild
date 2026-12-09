"""A guides environment's guides: publishing them, and deleting from MotherDuck the ones the repository dropped.
Publishing a dives environment goes through here too; its dives are in routes_dives."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import operations
from duckbuild.db import Conn
from duckbuild.web.context import Admin, NotFound, Operator

# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")


def environment_guides(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    """The environment's guides by topic and title, with the ones the repository dropped last."""
    return conn.execute(
        "select g.*, u.display_name as delete_requested_by_name from guides g"
        " left join users u on u.id = g.delete_requested_by"
        " where g.environment_id = %s order by g.missing_since nulls first, g.topic nulls first, lower(g.title)",
        (env_id,),
    ).fetchall()


def publishing_environment(
    conn: Conn, project: str, slug: str, kinds: tuple[str, ...] = ("guides",)
) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.kind = any(%s)",
        (project, slug, list(kinds)),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


@scoped.post("/{slug}/publish")
def publish(project: str, slug: str, ctx: Operator) -> Response:
    env = publishing_environment(ctx.conn, project, slug, ("guides", "dives"))
    assert ctx.user is not None
    publish = operations.publish_dives if env["kind"] == "dives" else operations.publish_guides
    run_id, _ = publish(ctx.conn, env["id"], "manual", ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@scoped.post("/{slug}/guides/{guide_id}/delete")
def delete_guide(project: str, slug: str, guide_id: int, ctx: Admin) -> Response:
    """Delete a guide the repository no longer has from MotherDuck. A guide still in the repository would only be
    published again, so it can't be deleted here."""
    env = publishing_environment(ctx.conn, project, slug)
    guide = ctx.conn.execute(
        "select * from guides where id = %s and environment_id = %s and missing_since is not null",
        (guide_id, env["id"]),
    ).fetchone()
    if guide is None:
        raise NotFound()
    assert ctx.user is not None
    run_id = operations.delete_guide(ctx.conn, guide, ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)
