"""Maintenance tasks: their pages, live logs and cancelling. They're listed on their environment's page."""

from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from duckbuild import audit, tasks
from duckbuild.db import Conn
from duckbuild.web import ansi
from duckbuild.web.context import NotFound, Operator

router = APIRouter()

TASK_COLUMNS = (
    "t.id, t.kind, t.status::text as status, t.trigger, t.git_ref, t.git_sha, t.pr_number, t.schema_override,"
    " t.database_override, t.dbt_version, t.duckdb_version, t.queued_at, t.started_at, t.finished_at,"
    " t.exit_code, t.error, t.cancel_requested,"
    " (select p.url from pull_requests p where p.project_id = t.project_id and p.number = t.pr_number) as pr_url,"
    " e.slug, pr.slug as project_slug, pr.repo_url, e.name as environment_name, e.id as environment_id,"
    " e.ref_kind::text as ref_kind, e.ref_name, e.project_id, u.display_name as triggered_by_name"
)
TASK_FROM = (
    " from tasks t join environments e on e.id = t.environment_id join projects pr on pr.id = e.project_id"
    " left join users u on u.id = t.triggered_by"
)


def recent(conn: Conn, environment_id: int, limit: int = 10) -> list[dict[str, Any]]:
    """An environment's latest tasks, for its page."""
    return conn.execute(
        f"select {TASK_COLUMNS} {TASK_FROM} where t.environment_id = %s order by t.id desc limit %s",
        (environment_id, limit),
    ).fetchall()


def _task(conn: Conn, task_id: int) -> dict[str, Any]:
    task = conn.execute(f"select {TASK_COLUMNS} {TASK_FROM} where t.id = %s", (task_id,)).fetchone()
    if task is None:
        raise NotFound()
    return task


@router.get("/tasks/{task_id}")
def show_task(task_id: int, ctx: Operator) -> Response:
    task = _task(ctx.conn, task_id)
    lines = ctx.conn.execute(
        "select seq, line from task_logs where task_id = %s order by seq", (task_id,)
    ).fetchall()
    return ctx.render(
        "tasks/detail.html",
        task=task,
        lines=lines,
        last_seq=lines[-1]["seq"] if lines else 0,
        finished=task["status"] in tasks.FINISHED,
    )


@router.get("/tasks/{task_id}/log.txt")
def download_log(task_id: int, ctx: Operator) -> Response:
    """The whole log as a plain text file, in order and without color codes."""
    _task(ctx.conn, task_id)
    rows = ctx.conn.execute(
        "select line from task_logs where task_id = %s order by seq", (task_id,)
    ).fetchall()
    return PlainTextResponse(
        "".join(f"{ansi.strip(row['line'])}\n" for row in rows),
        headers={
            "Content-Disposition": f'attachment; filename="task-{task_id}.log"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/tasks/{task_id}/log")
def task_log(task_id: int, ctx: Operator, after: int = 0) -> Response:
    """New log lines since `after`, for the live log. Reloads the page once the task finishes."""
    task = _task(ctx.conn, task_id)
    lines = ctx.conn.execute(
        "select seq, line from task_logs where task_id = %s and seq > %s order by seq limit 2000",
        (task_id, after),
    ).fetchall()
    if task["status"] in tasks.FINISHED and len(lines) < 2000:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    return ctx.render(
        "tasks/_log_update.html", task=task, lines=lines, last_seq=lines[-1]["seq"] if lines else after
    )


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int, ctx: Operator) -> Response:
    _task(ctx.conn, task_id)
    assert ctx.user is not None
    if tasks.request_cancel(ctx.conn, task_id):
        audit.record(ctx.conn, ctx.user["id"], "task.cancel", "task", task_id)
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)
