"""The page where a person approves an MCP client's OAuth request (see oauth.py), choosing what it may do as for a
token. Signing in first goes through the usual sign-in page, which comes back here."""

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from duckbuild import oauth, tokens
from duckbuild.web.context import Ctx, Viewer

router = APIRouter()

# The page can't be framed, so another site can't trick a click on Approve.
NO_FRAMES = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}


def _page(ctx: Ctx, request: dict | None, secret: str, form=None, errors=None, status: int = 200) -> Response:
    assert ctx.user is not None
    response = ctx.render(
        "auth/approve.html",
        oauth_request=request,
        secret=secret,
        destination=oauth.destination(request["redirect_uri"]) if request else None,
        token_scopes=tokens.scopes_for(ctx.user["role"]),
        token_form=form or (oauth.requested_form(ctx.user["role"], request["scopes"]) if request else {}),
        token_errors=errors or {},
        status_code=status if request else 404,
        standalone=True,
    )
    response.headers.update(NO_FRAMES)
    return response


@router.get(oauth.APPROVE_PATH)
def approve_page(ctx: Viewer, request: str = "") -> Response:
    return _page(ctx, oauth.pending(ctx.conn, request), request)


@router.post(oauth.APPROVE_PATH)
async def approve(ctx: Viewer) -> Response:
    assert ctx.user is not None
    data = await ctx.request.form()
    secret = str(data.get("request") or "")
    pending = oauth.pending(ctx.conn, secret)
    if pending is None:
        return _page(ctx, None, secret)
    if data.get("decision") != "approve":
        return RedirectResponse(oauth.deny(ctx.conn, pending), status_code=303)
    form = {k: str(v) for k, v in data.items()} | {"label": pending["client_name"]}
    values, errs = tokens.validate(
        form, ctx.user["role"], [str(v) for v in data.getlist("projects")], {p["id"] for p in ctx.projects}
    )
    if errs:
        return _page(ctx, pending, secret, values, errs, status=422)
    return RedirectResponse(oauth.approve(ctx.conn, pending, ctx.user["id"], values), status_code=303)
