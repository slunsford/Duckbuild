"""The FastAPI application: UI pages, sign-in, webhooks, and the API and MCP server."""

import hashlib
import logging
import re
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Route

from duckbuild import (
    auth,
    branding,
    checks,
    db,
    diffs,
    github,
    hosts,
    job_types,
    oauth,
    oidc,
    reconcile,
    runs,
    schedules,
    tasks,
)
from duckbuild.api import http as api_http
from duckbuild.api import mcp_server
from duckbuild.api import reference as api_reference
from duckbuild.docs import build as docs_build
from duckbuild.docs import site as docs_site
from duckbuild.settings import Settings, get_settings
from duckbuild.web import (
    ansi,
    routes_admin,
    routes_alerts,
    routes_auth,
    routes_dashboard,
    routes_dives,
    routes_docs,
    routes_environments,
    routes_flights,
    routes_github,
    routes_guides,
    routes_local,
    routes_oauth,
    routes_palette,
    routes_portable,
    routes_projects,
    routes_push,
    routes_reconcile,
    routes_reference,
    routes_runs,
    routes_schedules,
    routes_sign_in,
    routes_tasks,
    routes_updates,
    routes_webhooks,
    section_motion,
    settings_sections,
    trends,
)
from duckbuild.web.context import Forbidden, LoginRequired, NotFound, login_url
from duckbuild.web.paths import EnvironmentPathMiddleware

log = logging.getLogger(__name__)

PACKAGE = Path(str(resources.files("duckbuild")))
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Paths that authenticate each request themselves, without the session cookie: GitHub's signed webhooks, the API
# and MCP server's bearer tokens, and the OAuth endpoints MCP clients call.
TOKEN_PATHS = ("/webhooks/", "/api/", mcp_server.PATH, *oauth.CLIENT_PATHS)
# Where Caddy asks whether a host is one the instance moved from. Only Caddy reaches it, on the internal network.
OLD_HOST_PATH = "/internal/old-host"


class SameOriginMiddleware(BaseHTTPMiddleware):
    """Reject state-changing requests that come from another site.

    Session cookies are SameSite=Lax as well; this covers same-site subdomains
    and browsers that don't honour SameSite. The API and MCP server are left to their own checks: they take only a
    bearer token, never a cookie, so another site can't borrow a signed-in browser to call them.
    """

    def __init__(self, app, origin: str):
        super().__init__(app)
        self.origin = origin

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method in UNSAFE_METHODS and not path.startswith(TOKEN_PATHS):
            origin = request.headers.get("origin")
            fetch_site = request.headers.get("sec-fetch-site")
            if origin != self.origin and not (origin is None and fetch_site == "same-origin"):
                return PlainTextResponse("Cross-origin request refused.", status_code=403)
        return await call_next(request)


def asset_version() -> str:
    """A short hash of every static file's size and modification time.

    Asset URLs carry it, so a changed stylesheet or script is a new URL that no browser
    has cached. Stat calls are cheap enough to do on every page, which keeps it right
    under --reload, where editing CSS doesn't restart the server.
    """
    digest = hashlib.sha256()
    for path in sorted((PACKAGE / "static").rglob("*")):
        if path.is_file():
            stat = path.stat()
            digest.update(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns};".encode())
    return digest.hexdigest()[:10]


class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser checks before reusing, so a new release's CSS and JS show at once.

    The stylesheets @import each other, so a version in the URL wouldn't reach them; revalidating
    costs a 304 per file.
    """

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        # Icon fonts only change with a vendor upgrade, and they are hidden until they load, so revalidating
        # them on every page made the icons flash. Month-long caching keeps them there.
        fonts = str(full_path).endswith(".woff2")
        response.headers["Cache-Control"] = "public, max-age=2592000" if fonts else "no-cache"
        return response


def announce_setup_code(code: str, settings: Settings) -> None:
    bar = "=" * 64
    log.warning(
        "\n%s\n  Duckbuild isn't set up yet.\n  Open %s/setup and enter this one-time code:\n\n      %s\n\n"
        "  A new code is issued each time the server starts, and by `duckbuild setup-code`.\n%s",
        bar,
        settings.base_url,
        code,
        bar,
    )


@pass_context
def _env_url(context, project_slug: str, environment_slug: str) -> str:
    return context["ctx"].env_path(project_slug, environment_slug)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.migrate(settings.database_url)
        app.state.pool = db.open_pool(settings.database_url)
        with app.state.pool.connection() as conn:
            code = auth.ensure_setup_code(conn)
            oidc.encrypt_keys(conn, settings.sign_in_key)
            hosts.note_start(conn, settings)
        if code:
            announce_setup_code(code, settings)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            app.state.pool.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    mcp, mcp_app = mcp_server.build(app.state)
    app.state.templates = Jinja2Templates(directory=PACKAGE / "templates")
    app.state.templates.env.filters["duration"] = trends.duration
    app.state.templates.env.filters["utc"] = trends.utc
    app.state.templates.env.filters["zone"] = schedules.zone_label
    app.state.templates.env.filters["log_line"] = ansi.log_line
    app.state.templates.env.filters["run_name"] = trends.run_name
    app.state.templates.env.filters["run_label"] = trends.run_label
    app.state.templates.env.filters["task_name"] = lambda task: tasks.NAMES[task["kind"]]
    app.state.templates.env.filters["prose"] = api_reference.prose
    app.state.templates.env.filters["diff_headline"] = diffs.headline
    app.state.templates.env.filters["diff_rows"] = diffs.rows_summary
    app.state.templates.env.filters["diff_bar"] = diffs.bar
    app.state.templates.env.filters["diff_columns"] = diffs.changed_columns
    app.state.templates.env.filters["diff_changed_rows"] = diffs.changed_rows
    app.state.templates.env.filters["docs_status"] = docs_build.status_class
    app.state.templates.env.filters["is_reference"] = docs_site.is_reference
    app.state.templates.env.filters["has_reference"] = docs_site.has_reference
    app.state.templates.env.filters["breakable"] = docs_site.breakable
    app.state.templates.env.filters["breakable_path"] = docs_site.breakable_path
    app.state.templates.env.globals["job_type_label"] = job_types.label
    app.state.templates.env.globals["job_named_for_type"] = job_types.named_for_type
    app.state.templates.env.globals["job_takes_schedules"] = job_types.takes_schedules
    app.state.templates.env.filters["connection_check"] = checks.connection_state
    app.state.templates.env.filters["github_check"] = checks.github_state
    app.state.templates.env.globals["commit_url"] = github.commit_url
    app.state.templates.env.globals["icon_url"] = branding.icon_url
    app.state.templates.env.globals["mcp_server_name"] = branding.server_slug
    app.state.templates.env.globals["reconcile_alter_url"] = reconcile.alter_url
    app.state.templates.env.globals["og_image_url"] = branding.og_image_url
    app.state.templates.env.globals["env_url"] = _env_url
    app.state.templates.env.globals["run_url"] = runs.path
    app.state.templates.env.globals["settings_sections"] = settings_sections.SETTINGS_SECTIONS
    app.state.templates.env.globals["docs_title"] = routes_docs.docs_title
    app.state.templates.env.globals["section_motion"] = section_motion.section_motion
    app.state.templates.env.globals["sso_name"] = oidc.provider_name
    app.state.templates.env.globals["asset"] = lambda path: f"/static/{path}?v={asset_version()}"
    app.add_middleware(SameOriginMiddleware, origin=settings.origin)
    app.add_middleware(EnvironmentPathMiddleware)

    @app.get("/static/css/main.css", include_in_schema=False)
    def main_stylesheet() -> Response:
        """The main stylesheet, with each area's @import carrying the asset version too."""
        version = asset_version()
        css = (PACKAGE / "static" / "css" / "main.css").read_text()
        css = re.sub(r'@import url\("([^"?]+)"\)', rf'@import url("\1?v={version}")', css)
        return Response(css, media_type="text/css", headers={"Cache-Control": "no-cache"})

    app.mount("/static", RevalidatedStaticFiles(directory=PACKAGE / "static"), name="static")

    @app.get(OLD_HOST_PATH)
    def old_host(request: Request, domain: str = "") -> PlainTextResponse:
        """Caddy asks before getting a certificate for a host other than DOMAIN: yes for one the instance moved from,
        so links to it still lead here. The Caddyfile keeps this path off the public site. Ahead of every other route, so
        none answers it instead: Caddy follows a redirect, and a sign-in page would say yes to any host."""
        with request.app.state.pool.connection() as conn:
            known = hosts.old_host(conn, domain, settings.rp_id)
        return PlainTextResponse("ok" if known else "no", status_code=200 if known else 404)

    app.include_router(api_http.router)
    app.include_router(routes_reference.router)
    # The exact path, so a client posting to /mcp isn't redirected to /mcp/.
    app.router.routes.append(Route(mcp_server.PATH, mcp_app, methods=["GET", "POST", "DELETE"]))
    app.router.routes.extend(oauth.routes(app.state))
    app.include_router(routes_oauth.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_push.router)
    app.include_router(routes_sign_in.router)
    app.include_router(routes_dashboard.router)
    app.include_router(routes_docs.router)
    app.include_router(routes_environments.router)
    app.include_router(routes_environments.legacy)
    app.include_router(routes_local.router)
    app.include_router(routes_local.developing)
    # Before the runs' own pages, which share /runs/ with a deleted flight's runs.
    app.include_router(routes_flights.router)
    app.include_router(routes_runs.router)
    app.include_router(routes_tasks.router)
    app.include_router(routes_schedules.router)
    app.include_router(routes_alerts.router)
    app.include_router(routes_webhooks.router)
    app.include_router(routes_portable.router)
    app.include_router(routes_projects.router)
    app.include_router(routes_reconcile.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_updates.router)
    app.include_router(routes_admin.public)
    app.include_router(routes_github.router)
    app.include_router(routes_palette.router)
    # Last: /<project>/<environment>/… would otherwise shadow fixed paths such as /runs/command. A run's pages come
    # first of them, since no environment can be called runs.
    app.include_router(routes_runs.numbered)
    app.include_router(routes_reconcile.scoped)
    app.include_router(routes_flights.scoped)
    app.include_router(routes_guides.scoped)
    app.include_router(routes_dives.scoped)
    app.include_router(routes_environments.scoped)
    app.include_router(routes_runs.scoped)
    app.include_router(routes_alerts.scoped)
    app.include_router(routes_webhooks.scoped)

    @app.get("/admin")
    def settings_home() -> Response:
        return RedirectResponse("/admin/projects", status_code=303)

    @app.get("/healthz")
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.exception_handler(LoginRequired)
    def on_login_required(request: Request, exc: LoginRequired) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": login_url(exc.next_path)})
        return RedirectResponse(login_url(exc.next_path), status_code=303)

    @app.exception_handler(Forbidden)
    def on_forbidden(request: Request, exc: Forbidden) -> Response:
        return _error_page(request, 403, "You don't have access to this page.")

    @app.exception_handler(NotFound)
    def on_not_found(request: Request, exc: NotFound) -> Response:
        return _error_page(request, 404, "That page doesn't exist.")

    @app.exception_handler(runs.InactiveEnvironment)
    def on_inactive(request: Request, exc: runs.InactiveEnvironment) -> Response:
        return _error_page(request, 409, str(exc))

    return app


def _error_page(request: Request, status: int, message: str) -> HTMLResponse:
    templates: Jinja2Templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "error.html",
        {"status": status, "message": message, "instance": None, "user": None, "ctx": None},
        status_code=status,
    )
