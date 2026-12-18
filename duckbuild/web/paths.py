"""Where an environment's pages live.

With one project they're at /<environment>, with several at /<project>/<environment>. This middleware makes both
work: with one project it routes /prod/settings to /main/prod/settings, and with several it redirects /prod/settings to the
full path, so a link made while there was one project keeps working once there are two.
"""

import re
from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from duckbuild import auth
from duckbuild.db import Conn
from duckbuild.web.context import PROJECT_COOKIE, login_url

# The app's own top-level paths. A project's or an environment's slug can't be one of these, or its pages
# would be shadowed by (or shadow) the app's own. An environment that had its slug before the app did keeps it, at its
# full path (Ctx.env_path).
RESERVED_SLUGS = frozenset(
    {
        "account",
        "admin",
        "api",
        "apple-touch-icon",
        "auth",
        "avatars",
        "blackouts",
        "brand",
        "docs",
        "environments",
        "favicon",
        "flights",
        "healthz",
        "internal",
        "invite",
        "jobs",
        "login",
        "logout",
        "manifest",
        "mcp",
        "oauth",
        "oidc",
        "palette",
        "passkeys",
        "projects",
        "recipients",
        "recover",
        "runs",
        "schedules",
        "setup",
        "static",
        "tasks",
        "sw",
        "webhooks",
        "writing-pages",
    }
)
FIRST_SEGMENT = re.compile(r"^/([^/]+)")
# A run's pages, /<project>/runs/<number>: always the full path, which no environment's page can be.
RUN_PAGE = re.compile(r"^/[^/]+/runs/")


def resolve(conn: Conn, first: str, cookie_project: str | None, signed_in: bool) -> tuple[str, str] | None:
    """What to do with a path starting with `first`: ("rewrite" | "redirect", project slug), or None to leave it.

    A signed-out visitor is sent to sign in without saying whether the environment exists; after signing in, the
    short path they asked for redirects."""
    projects = [r["slug"] for r in conn.execute("select slug from projects").fetchall()]
    if not projects:
        return None
    has_environment = lambda project: bool(  # noqa: E731
        conn.execute(
            "select 1 from environments e join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s",
            (project, first),
        ).fetchone()
    )
    if len(projects) == 1:
        # The one project's slug may also be an environment's slug; the environment wins, as every link is short.
        if first not in projects or has_environment(projects[0]):
            return "rewrite", projects[0]
        return None
    if first in projects:
        return None
    if not signed_in:
        return "login", ""
    owners = [
        r["slug"]
        for r in conn.execute(
            "select p.slug from environments e join projects p on p.id = e.project_id where e.slug = %s",
            (first,),
        ).fetchall()
    ]
    if len(owners) == 1:
        return "redirect", owners[0]
    # The same slug in several projects: the one picked in the nav, if it has one.
    return ("redirect", cookie_project) if cookie_project and cookie_project in owners else None


class EnvironmentPathMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        match = FIRST_SEGMENT.match(scope["path"]) if scope["type"] == "http" else None
        first = match.group(1) if match else ""
        if not first or "." in first or first in RESERVED_SLUGS or RUN_PAGE.match(scope["path"]):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        pool = request.app.state.pool

        def lookup() -> tuple[str, str] | None:
            with pool.connection() as conn:
                user = auth.user_for_session(conn, request.cookies.get(auth.SESSION_COOKIE))
                return resolve(conn, first, request.cookies.get(PROJECT_COOKIE), user is not None)

        found: tuple[str, str] | None = await run_in_threadpool(lookup)
        if found is None:
            await self.app(scope, receive, send)
        elif found[0] == "rewrite":
            rewritten: dict[str, Any] = {
                "path": f"/{found[1]}{scope['path']}",
                "raw_path": f"/{found[1]}".encode() + scope.get("raw_path", scope["path"].encode()),
            }
            # Sign-in sends people back to what they asked for, not to the project's full path.
            await self.app({**scope, **rewritten, "duckbuild_original_path": scope["path"]}, receive, send)
        elif found[0] == "login":
            await RedirectResponse(login_url(scope["path"]), status_code=303)(scope, receive, send)
        else:
            query = f"?{scope['query_string'].decode()}" if scope.get("query_string") else ""
            # 307 keeps the method and body, so a form posted to a short path still arrives.
            target = f"/{found[1]}{quote(scope['path'])}{query}"
            await RedirectResponse(target, status_code=307)(scope, receive, send)
