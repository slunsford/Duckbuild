"""A flights environment's flights: deploying them, their pages, and their runs in MotherDuck."""

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duck_wrangler import flights, operations
from duck_wrangler.db import Conn
from duck_wrangler.web.context import NotFound, Operator, Viewer

# At /<project>/<environment>/…; included with the other environment pages.
scoped = APIRouter(prefix="/{project}")

FLIGHT_COLUMNS = (
    "f.*, e.name as environment_name, e.slug, e.flights_dir, p.slug as project_slug, p.repo_url,"
    " r.id as last_run_id, r.run_number as last_run_number, r.status as last_status,"
    " coalesce(r.started_at, r.created_at) as last_run_at"
)
FLIGHT_FROM = (
    " from flights f join environments e on e.id = f.environment_id join projects p on p.id = e.project_id"
    " left join lateral (select * from flight_runs x where x.flight_id = f.id"
    "   order by x.run_number desc nulls first, x.id desc limit 1) r on true"
)


def environment_flights(conn: Conn, env_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where f.environment_id = %s order by f.missing_since nulls first,"
        " lower(f.name)",
        (env_id,),
    ).fetchall()


def _flights_environment(conn: Conn, project: str, slug: str) -> dict[str, Any]:
    env = conn.execute(
        "select e.*, p.slug as project_slug from environments e join projects p on p.id = e.project_id"
        " where p.slug = %s and e.slug = %s and e.kind = 'flights'",
        (project, slug),
    ).fetchone()
    if env is None:
        raise NotFound()
    return env


def _flight(conn: Conn, project: str, slug: str, name: str) -> dict[str, Any]:
    flight = conn.execute(
        f"select {FLIGHT_COLUMNS} {FLIGHT_FROM} where p.slug = %s and e.slug = %s and f.name = %s",
        (project, slug, name),
    ).fetchone()
    if flight is None:
        raise NotFound()
    return flight


def _flight_run(conn: Conn, flight: dict[str, Any], run_id: int) -> dict[str, Any]:
    run = conn.execute(
        "select r.*, u.display_name as requested_by_name from flight_runs r"
        " left join users u on u.id = r.requested_by where r.id = %s and r.flight_id = %s",
        (run_id, flight["id"]),
    ).fetchone()
    if run is None:
        raise NotFound()
    return run


def flight_url(flight: dict[str, Any], env_path: str) -> str:
    return f"{env_path}/flights/{quote(flight['name'], safe='')}"


@scoped.post("/{slug}/deploy")
def deploy(project: str, slug: str, ctx: Operator) -> Response:
    env = _flights_environment(ctx.conn, project, slug)
    assert ctx.user is not None
    run_id, _ = operations.deploy_flights(ctx.conn, env["id"], "manual", ctx.user["id"])
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@scoped.get("/{slug}/flights/{name}")
def show_flight(project: str, slug: str, name: str, ctx: Viewer) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    recent = ctx.conn.execute(
        "select * from flight_runs where flight_id = %s order by run_number desc nulls first, id desc limit 50",
        (flight["id"],),
    ).fetchall()
    return ctx.render(
        "flights/detail.html",
        flight=flight,
        runs=recent,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        active=any(r["status"] in flights.ACTIVE for r in recent),
    )


@scoped.post("/{slug}/flights/{name}/run")
def run_flight(project: str, slug: str, name: str, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    assert ctx.user is not None
    run_id = operations.start_flight(ctx.conn, flight, ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)


@scoped.get("/{slug}/flights/{name}/runs/{run_id}")
def show_flight_run(project: str, slug: str, name: str, run_id: int, ctx: Viewer) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    run = _flight_run(ctx.conn, flight, run_id)
    return ctx.render(
        "flights/run.html",
        flight=flight,
        run=run,
        url=flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"])),
        finished=run["status"] in flights.FINISHED,
        log_lines=flights.LOG_LINES,
    )


@scoped.post("/{slug}/flights/{name}/runs/{run_id}/cancel")
def cancel_flight_run(project: str, slug: str, name: str, run_id: int, ctx: Operator) -> Response:
    flight = _flight(ctx.conn, project, slug, name)
    run = _flight_run(ctx.conn, flight, run_id)
    assert ctx.user is not None
    operations.cancel_flight_run(ctx.conn, run["id"], ctx.user["id"])
    url = flight_url(flight, ctx.env_path(flight["project_slug"], flight["slug"]))
    return RedirectResponse(f"{url}/runs/{run_id}", status_code=303)
