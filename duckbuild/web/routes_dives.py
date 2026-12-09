"""A dives environment's dives, and deleting from MotherDuck the ones the repository dropped. Publishing goes
through the same route as a guides environment's, in routes_guides."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import operations
from duckbuild.db import Conn
from duckbuild.web.context import Admin, NotFound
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


@scoped.post("/{slug}/dives/{dive_id}/delete")
def delete_dive(project: str, slug: str, dive_id: int, ctx: Admin) -> Response:
    """Delete a dive the repository no longer has from MotherDuck. A dive still in the repository would only be
    published again, so it can't be deleted here."""
    env = publishing_environment(ctx.conn, project, slug, ("dives",))
    dive = ctx.conn.execute(
        "select * from dives where id = %s and environment_id = %s and missing_since is not null",
        (dive_id, env["id"]),
    ).fetchone()
    if dive is None:
        raise NotFound()
    assert ctx.user is not None
    run_id = operations.delete_dive(ctx.conn, dive, ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)
