"""Per-request context: the connection, the signed-in user, the instance's branding."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from duckbuild import auth, checks, hosts
from duckbuild.db import Conn
from duckbuild.settings import Settings

PROJECT_COOKIE = "duckbuild_project"
VIEW_AS_COOKIE = "duckbuild_view_as"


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
    # Every project, by name, and the one the pages show: the one picked in the nav, else the first.
    projects: list[dict[str, Any]] = field(default_factory=list)
    project: dict[str, Any] | None = None
    flash: list[str] = field(default_factory=list)
    _run_blockers: dict[int, dict[str, Any] | None] = field(default_factory=dict)

    def env_path(self, project_slug: str, environment_slug: str) -> str:
        """An environment's page: /<environment> while there is one project, else /<project>/<environment>. One made
        before the app took its slug for a page of its own has the full path either way."""
        from duckbuild.web.paths import RESERVED_SLUGS

        if len(self.projects) == 1 and environment_slug not in RESERVED_SLUGS:
            return f"/{environment_slug}"
        return f"/{project_slug}/{environment_slug}"

    def project_path(self, project_slug: str | None = None) -> str:
        """A project's page in Settings, which lists its environments: the current project's, unless another is
        named."""
        slug = project_slug or (self.project["slug"] if self.project else None)
        return f"/admin/projects/{slug}" if slug else "/admin/projects"

    def environments_path(self, project_slug: str | None = None) -> str:
        """A project's environments, on the Deploy page's Environments tab; /new and /reconcile hang off it."""
        slug = project_slug or (self.project["slug"] if self.project else None)
        return f"/projects/{slug}/environments" if slug else "/environments"

    def docs_nav(self) -> list[tuple[str, str]]:
        """The current project's docs sites this person may read, as (url, environment name), for the sidebar.
        Pull request previews are left out. In the docs' own order: production, then those marked for viewers."""
        if self.user is None or self.project is None:
            return []
        rows = self.conn.execute(
            "select e.slug, e.name from docs_sites d join environments e on e.id = d.environment_id"
            " where d.pr_number is null and e.project_id = %s and e.active and (not %s or e.for_viewers)"
            " order by e.production desc, e.for_viewers desc, lower(e.name)",
            (self.project["id"], self.user["role"] == "viewer"),
        ).fetchall()
        prefix = "/docs/" if len(self.projects) == 1 else f"/docs/{self.project['slug']}/"
        return [(f"{prefix}{r['slug']}/", r["name"]) for r in rows]

    @cached_property
    def flights_environments(self) -> int:
        """How many environments of the project have flights. With one, a flight needn't say which it's in."""
        if self.project is None:
            return 0
        return self.conn.execute(
            "select count(*) as n from environments where project_id = %s and active and raw_database is not null",
            (self.project["id"],),
        ).fetchone()["n"]

    @cached_property
    def has_flights(self) -> bool:
        """Whether there's a Flights tab: while an environment deploys flights or still has some, and while runs of
        deleted ones are kept."""
        if self.project is None:
            return False
        return self.flights_environments > 0 or bool(
            self.conn.execute(
                "select 1 from flights f join environments e on e.id = f.environment_id"
                " where e.project_id = %(p)s and e.active"
                " union all select 1 from flight_runs where project_id = %(p)s and flight_id is null limit 1",
                {"p": self.project["id"]},
            ).fetchone()
        )

    @cached_property
    def command_environments(self) -> list[dict[str, Any]]:
        """Where Run Command can run, production first: the project's environments that build with dbt or have flights,
        each with whether it `builds`, so it can be deferred to, and the names of its `flights`, to suggest."""
        if self.project is None or not self.can("operator"):
            return []
        return self.conn.execute(
            "select id, slug, name, target_database is not null as builds,"
            " array(select f.name from flights f where f.environment_id = e.id and f.flight_id is not null"
            "  order by lower(f.name)) as flights"
            " from environments e where project_id = %s and active"
            " and (target_database is not null or raw_database is not null)"
            " order by production desc, target_database is null, name",
            (self.project["id"],),
        ).fetchall()

    @cached_property
    def deploy_tabs(self) -> list[tuple[str, str, str]]:
        """The Deploy page's tabs, as (path, label, icon). Flights is there only while the project has
        flights."""
        return [
            ("/runs", "Runs", "fa-solid fa-play"),
            *([("/flights", "Flights", "fa-solid fa-paper-plane")] if self.has_flights else []),
            ("/jobs", "Jobs", "fa-solid fa-list-check"),
            ("/environments", "Environments", "fa-solid fa-layer-group"),
        ]

    def host_change(self) -> dict[str, Any] | None:
        """The move to this host name, with what's left of it, for admins on the Settings pages."""
        if not self.can("admin"):
            return None
        return hosts.latest(self.conn, self.settings)

    def members(self) -> list[dict[str, Any]]:
        """Everyone with an active account, by name, for fields that suggest people. Not service accounts."""
        return self.conn.execute(
            "select display_name, email from users where kind = 'person' and disabled_at is null"
            " order by lower(display_name), email"
        ).fetchall()

    def use_project(self, slug: str) -> dict[str, Any]:
        """Show the project a page's path names, in the nav too. Raises NotFound if there isn't one."""
        project = next((p for p in self.projects if p["slug"] == slug), None)
        if project is None:
            raise NotFound()
        self.project = project
        return project

    @property
    def project_id(self) -> int | None:
        return self.project["id"] if self.project else None

    def run_blocker(self, project_id: int) -> dict[str, Any] | None:
        """Why a project's jobs can't run (checks.run_blocker), or None, asked once a page."""
        if project_id not in self._run_blockers:
            self._run_blockers[project_id] = checks.project_run_blocker(self.conn, project_id)
        return self._run_blockers[project_id]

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


def current_project(projects: list[dict[str, Any]], slug: str | None) -> dict[str, Any] | None:
    """The project named by the cookie, or the first one if it's missing or was deleted."""
    return next((p for p in projects if p["slug"] == slug), projects[0] if projects else None)


def can_view_as(user: dict[str, Any] | None, settings: Settings) -> bool:
    """Who may see the app as a lower role: admins, and anyone on the dev server."""
    return user is not None and (settings.dev or user.get("own_role", user["role"]) == "admin")


def view_as(user: dict[str, Any] | None, role: str | None) -> dict[str, Any] | None:
    """ "View as": the user with a lower role than their own, picked in the command palette. Never a higher one.
    `own_role` keeps theirs, to switch back."""
    if user is None:
        return None
    lower = role in auth.ROLES and auth.has_role(user, role)
    return {**user, "role": role if lower else user["role"], "own_role": user["role"]}


def get_ctx(request: Request, conn: Annotated[Conn, Depends(get_conn)]) -> Ctx:
    instance = conn.execute(
        "select instance.*, o.width as og_image_width, o.height as og_image_height from instance"
        " left join brand_images o on o.kind = 'og_image'"
    ).fetchone()
    assert instance is not None
    user = auth.user_for_session(conn, request.cookies.get(auth.SESSION_COOKIE))
    if can_view_as(user, request.app.state.settings):
        user = view_as(user, request.cookies.get(VIEW_AS_COOKIE))
    projects = conn.execute("select id, slug, name from projects order by lower(name), id").fetchall()
    return Ctx(
        request=request,
        conn=conn,
        settings=request.app.state.settings,
        templates=request.app.state.templates,
        instance=instance,
        user=user,
        projects=projects,
        project=current_project(projects, request.cookies.get(PROJECT_COOKIE)),
    )


def require(role: str):
    def dependency(ctx: Annotated[Ctx, Depends(get_ctx)]) -> Ctx:
        if ctx.user is None:
            path = ctx.request.scope.get("duckbuild_original_path", ctx.request.url.path)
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
