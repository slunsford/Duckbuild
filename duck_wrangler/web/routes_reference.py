"""The API reference: every tool the API and MCP server offer, for anyone signed in to read."""

from fastapi import APIRouter
from fastapi.responses import Response

from duck_wrangler import tokens
from duck_wrangler.api import reference
from duck_wrangler.api import tools as _tools  # noqa: F401  (registers the tools)
from duck_wrangler.api.mcp_server import PATH as MCP_PATH
from duck_wrangler.web.context import Viewer

router = APIRouter()


@router.get("/api")
def api_reference(ctx: Viewer) -> Response:
    assert ctx.user is not None
    base = ctx.settings.base_url
    return ctx.render(
        "api_reference.html",
        mcp_url=f"{base}{MCP_PATH}",
        api_url=f"{base}/api/v1",
        my_scopes=tokens.scopes_for(ctx.user["role"]),
        **reference.build(base),
    )
