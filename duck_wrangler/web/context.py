"""Per-request context: the connection, the signed-in user, the instance's branding."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from duck_wrangler import auth
from duck_wrangler.db import Conn
from duck_wrangler.settings import Settings


class LoginRequired(Exception):
    def __init__(self, next_path: str):
        self.next_path = next_path


class Forbidden(Exception):
    pass


class NotFound(Exception):
    pass


@dataclass
class Ctx:
    request: Request
    conn: Conn
    settings: Settings
    templates: Jinja2Templates
    instance: dict[str, Any]
    user: dict[str, Any] | None
    flash: list[str] = field(default_factory=list)

    def can(self, role: str) -> bool:
        return auth.has_role(self.user, role)

    def render(self, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
        return self.templates.TemplateResponse(
            self.request,
            name,
            {"ctx": self, "instance": self.instance, "user": self.user, **context},
            status_code=status_code,
        )


def get_conn(request: Request) -> Iterator[Conn]:
    # Commits when the request finishes without an exception, rolls back otherwise.
    with request.app.state.pool.connection() as conn:
        yield conn


def get_ctx(request: Request, conn: Annotated[Conn, Depends(get_conn)]) -> Ctx:
    instance = conn.execute("select * from instance").fetchone()
    assert instance is not None
    return Ctx(
        request=request,
        conn=conn,
        settings=request.app.state.settings,
        templates=request.app.state.templates,
        instance=instance,
        user=auth.user_for_session(conn, request.cookies.get(auth.SESSION_COOKIE)),
    )


def require(role: str):
    def dependency(ctx: Annotated[Ctx, Depends(get_ctx)]) -> Ctx:
        if ctx.user is None:
            path = ctx.request.url.path
            if ctx.request.url.query:
                path += "?" + ctx.request.url.query
            raise LoginRequired(path)
        if not ctx.can(role):
            raise Forbidden()
        return ctx

    return dependency


# Route parameter types: `ctx: Viewer` signs the request in and requires at least that role.
Public = Annotated[Ctx, Depends(get_ctx)]
Viewer = Annotated[Ctx, Depends(require("viewer"))]
Operator = Annotated[Ctx, Depends(require("operator"))]
Admin = Annotated[Ctx, Depends(require("admin"))]


def login_url(next_path: str) -> str:
    return "/login?next=" + quote(next_path, safe="/")
