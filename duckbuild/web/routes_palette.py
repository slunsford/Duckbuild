"""The ⌘K command palette: every place a person can go, listed once and filtered in the browser as they type."""

from fastapi import APIRouter
from fastapi.responses import Response

from duckbuild import auth
from duckbuild.web.context import Ctx, Viewer, can_view_as
from duckbuild.web.routes_docs import docs_title, palette_entries, readable_sites, site_url
from duckbuild.web.settings_sections import SETTINGS_SECTIONS

router = APIRouter()

# Each entry: path, title, icon, and the settings on that page, so typing one finds the page that holds it.
PAGES = [
    ("/", "Dashboard", "fa-solid fa-gauge-high", "overview stats trends"),
    ("/runs", "Runs", "fa-solid fa-play", "history logs"),
    ("/flights", "Flights", "fa-solid fa-paper-plane", "motherduck ingest"),
    ("/jobs", "Jobs", "fa-solid fa-list-check", "schedules triggers"),
    (
        "/environments",
        "Environments",
        "fa-solid fa-layer-group",
        "databases shares profiles.yml local reconcile",
    ),
    ("/api", "API Reference", "fa-solid fa-book", "api mcp tools tokens json endpoints agents claude code"),
    (
        "/writing-pages",
        "Writing Pages",
        "fa-solid fa-pen-nib",
        "docs pages markdown callouts badges cards diagrams agents claude code",
    ),
]


def _docs_pages(ctx: Ctx) -> list[tuple[str, str, str, str]]:
    """The docs this person may read: one entry, or one per site once there are several."""
    assert ctx.user is not None
    sites = readable_sites(ctx.conn, ctx.user)
    if len(sites) <= 1:
        return [("/docs", "Docs", "fa-solid fa-book", "documentation models metrics sources")]
    several = len(ctx.projects) > 1
    return [
        (
            site_url(len(ctx.projects), s["project_slug"], s["environment_slug"]),
            docs_title(s["project_name"], s["environment_name"], s["production"]),
            "fa-solid fa-book",
            f"documentation models metrics sources {s['project_name'] if several else ''}".strip(),
        )
        for s in sites
    ]


# The Account page's tabs, each hinted "Account" so they don't read as the settings pages of the same names. Local
# Development is for operators.
ACCOUNT = [
    (
        "/account",
        "API & Agents",
        "fa-solid fa-code",
        "api tokens connected apps mcp oauth claude code profile photo sign out",
    ),
    (
        "/account/local",
        "Local Development",
        "fa-solid fa-laptop-code",
        "motherduck tokens profiles.yml setup",
    ),
    ("/account/notifications", "Notifications", "fa-solid fa-bell", "push devices phone alerts"),
    ("/account/passkeys", "Passkeys", "fa-solid fa-key", "sign in security keys"),
]


TOKEN = ("/account#new-api-token", "New API Token", "fa-solid fa-key", "", "add create make mcp agents")


def _actions(ctx: Ctx, environments: list) -> list[tuple[str, str, str, str, str]]:
    """Each entry: path, label, icon, hint and terms. Everyone can make an API token; operators can run a command in
    the project showing, which opens the Run Command sheet on the page they're on; admins also get the create forms
    and the reconcile check, the project ones in the project showing, which the hint names once there are several."""
    project = ctx.project
    hint = project["name"] if project and len(ctx.projects) > 1 else ""
    if not ctx.can("admin"):
        return [TOKEN]
    mine = [e for e in environments if project and e["project_slug"] == project["slug"]]
    actions = []
    if project:
        if mine:
            actions.append(("/jobs/new", "New Job", "fa-solid fa-plus", hint, "add create schedule"))
        actions.append(
            (f"{ctx.environments_path()}/new", "New Environment", "fa-solid fa-plus", hint, "add create")
        )
        if mine:
            actions.append(
                (
                    f"{ctx.environments_path()}/reconcile",
                    "Reconcile",
                    "fa-solid fa-scale-balanced",
                    hint,
                    "check plan motherduck databases shares drift",
                )
            )
    return [
        *actions,
        ("/admin/projects/new", "New Project", "fa-solid fa-plus", "", "add create repository"),
        ("/admin/projects/import", "Import Project", "fa-solid fa-file-import", "", "upload export"),
        ("/admin/connections/new", "New Connection", "fa-solid fa-plus", "", "add create motherduck token"),
        (
            "/admin/users#invite",
            "Invite Person",
            "fa-solid fa-user-plus",
            "",
            "add new people user account email",
        ),
        (
            "/admin/service-accounts#new-service-account",
            "New Service Account",
            "fa-solid fa-robot",
            "",
            "add create bot automation",
        ),
        TOKEN,
    ]


def _view_as(ctx: Ctx) -> list[str]:
    """The roles to see the app as: the person's own and those below it, less the one showing."""
    if ctx.user is None or not can_view_as(ctx.user, ctx.settings):
        return []
    own = auth.ROLES.index(ctx.user["own_role"])
    return [role for role in auth.ROLES[: own + 1] if role != ctx.user["role"]]


@router.get("/palette")
def palette(ctx: Viewer, docs: str = "") -> Response:
    """The menu's entries, as a fragment the dialog loads the first time it opens. On a docs page, `docs` is the
    site's path, and its entries come first."""
    admin = ctx.can("admin")
    docs_group = palette_entries(ctx, docs) if docs.startswith("/docs/") else None
    several = len(ctx.projects) > 1
    if not ctx.can("operator"):
        # Viewers have the dashboard, docs and their account; jobs, runs and environments are for operators.
        return ctx.render(
            "_palette.html",
            pages=[PAGES[0], *_docs_pages(ctx)],
            account=[a for a in ACCOUNT if a[0] != "/account/local"],
            settings=[],
            actions=_actions(ctx, []),
            environments=[],
            jobs=[],
            several=several,
            view_as=_view_as(ctx),
            docs=docs_group,
        )
    environments = ctx.conn.execute(
        "select e.name, e.slug, p.slug as project_slug, p.name as project_name"
        " from environments e join projects p on p.id = e.project_id where e.active order by p.name, e.name"
    ).fetchall()
    jobs = ctx.conn.execute(
        "select j.id, j.name, e.name as environment_name, e.project_id, p.name as project_name"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " where e.active order by p.name, j.name"
    ).fetchall()
    return ctx.render(
        "_palette.html",
        # Flights only while the project has flights, as on the Deploy page.
        pages=[
            PAGES[0],
            *_docs_pages(ctx),
            *[p for p in PAGES[1:] if p[0] != "/flights" or any(t[0] == p[0] for t in ctx.deploy_tabs)],
        ],
        account=ACCOUNT,
        settings=SETTINGS_SECTIONS if admin else [],
        actions=_actions(ctx, environments),
        environments=environments,
        jobs=jobs,
        several=several,
        view_as=_view_as(ctx),
        docs=docs_group,
    )
