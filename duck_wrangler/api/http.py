"""The JSON API, under /api/v1, for apps and scripts. The MCP server at /mcp offers the same tools.

    GET  /api/v1              the tools this token may call, with their input schemas and annotations
    POST /api/v1/<tool>       call one, with its arguments as a JSON object

Both take an API token as `Authorization: Bearer <token>`, never a session cookie, so a page on another site can't
make a signed-in browser call them. Errors are {"error": {"kind", "message"}} with a fitting status.
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from duck_wrangler import tokens
from duck_wrangler.api import registry
from duck_wrangler.api import tools as _tools  # noqa: F401  (registers the tools)

router = APIRouter(prefix="/api/v1")

VERSION = "v1"


def error(status: int, kind: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"kind": kind, "message": message}}, status_code=status, headers=headers)


def unauthorized(message: str) -> JSONResponse:
    return error(401, "unauthorized", message, {"WWW-Authenticate": 'Bearer realm="duck-wrangler"'})


def identify(request: Request) -> tokens.Identity:
    with request.app.state.pool.connection() as conn:
        return tokens.authenticate(conn, request.headers.get("authorization"))


@router.get("")
async def list_tools(request: Request) -> JSONResponse:
    try:
        identity = await run_in_threadpool(identify, request)
    except tokens.TokenError as e:
        return unauthorized(str(e))
    return JSONResponse(
        {
            "version": VERSION,
            "token": {"label": identity.label, "owner": identity.user["email"], "scopes": identity.scopes},
            "tools": [t.describe() for t in registry.available(identity)],
        }
    )


@router.post("/{name}")
async def call_tool(name: str, request: Request) -> JSONResponse:
    try:
        identity = await run_in_threadpool(identify, request)
    except tokens.TokenError as e:
        return unauthorized(str(e))
    body = await request.body()
    try:
        args: Any = await request.json() if body.strip() else {}
    except ValueError:
        return error(400, "invalid", "The body should be a JSON object of the tool's arguments.")
    try:
        result = await run_in_threadpool(
            registry.run, request.app.state.pool, request.app.state.settings, identity, name, args
        )
    except registry.ToolError as e:
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        return error(e.status, e.kind, e.message, headers)
    return JSONResponse(result)
