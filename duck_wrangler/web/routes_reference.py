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
    mcp_url, api_url = f"{base}{MCP_PATH}", f"{base}/api/v1"
    data = reference.build(base)
    return ctx.render(
        "api_reference.html",
        # Anyone can make a token that queries metrics; the role caps the rest.
        my_scopes=["query", *tokens.scopes_for(ctx.user["role"])],
        markdown=reference.markdown(data, mcp_url=mcp_url, api_url=api_url),
        mcp_url=mcp_url,
        api_url=api_url,
        **data,
    )
