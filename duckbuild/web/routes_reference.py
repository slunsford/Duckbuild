"""The references: every tool the API and MCP server offer, for anyone signed in to read, and the guide to writing
docs pages, for operators and admins."""

from fastapi import APIRouter
from fastapi.responses import Response
from markupsafe import Markup

from duckbuild import branding, entra, tokens
from duckbuild.api import reference
from duckbuild.api import tools as _tools  # noqa: F401  (registers the tools)
from duckbuild.api.mcp_server import PATH as MCP_PATH
from duckbuild.docs import content
from duckbuild.web.context import Operator, Viewer

router = APIRouter()


@router.get("/api")
def api_reference(ctx: Viewer) -> Response:
    assert ctx.user is not None
    base = ctx.settings.base_url
    mcp_url, api_url = f"{base}{MCP_PATH}", f"{base}/api/v1"
    name = ctx.instance["name"]
    data = branding.named(reference.build(base, ctx.instance["api_rate_limit"]), name)
    # Apps that sign people in with Entra ID can send their access tokens for these scopes (entra.py).
    data["entra_api"] = f"api://{ctx.instance['oidc_client_id']}" if entra.accepted(ctx.instance) else None
    return ctx.render(
        "api_reference.html",
        # Anyone can make a token that queries metrics; the role caps the rest.
        my_scopes=["query", *tokens.scopes_for(ctx.user["role"])],
        markdown=branding.named(
            reference.markdown(data, mcp_url=mcp_url, api_url=api_url, server=branding.server_slug(name)),
            name,
        ),
        mcp_url=mcp_url,
        api_url=api_url,
        **data,
    )


@router.get("/writing-pages")
def writing_pages(ctx: Operator) -> Response:
    text = branding.named(content.pages_guide(), ctx.instance["name"])
    _, body = content.front_matter(text)
    html, contents = content.anchor_headings(content.markdown(body))
    return ctx.render(
        "pages_guide.html",
        # Sanitized as any page is, though it's the package's own.
        body_html=Markup(content.without_title(html, "Writing Pages")),
        contents=contents,
        markdown=text,
    )
