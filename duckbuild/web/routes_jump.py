"""The ⌘K jump menu: every place a person can go, listed once and filtered in the browser as they type."""

from fastapi import APIRouter
from fastapi.responses import Response

from duckbuild.web.context import Ctx, Viewer
from duckbuild.web.routes_docs import jump_entries, readable_sites, site_url

router = APIRouter()

# Each entry: path, title, icon, and the settings on that page, so typing one finds the page that holds it.
PAGES = [
    ("/", "Dashboard", "fa-solid fa-gauge-high", "overview stats trends"),
    ("/jobs", "Jobs", "fa-solid fa-rocket", "schedules triggers"),
    ("/runs", "Runs", "fa-solid fa-play", "history logs"),
    (
        "/environments",
        "Environments",
        "fa-solid fa-layer-group",
        "databases shares profiles.yml local reconcile",
    ),
    ("/account", "Account", "fa-regular fa-circle-user", "profile display name passkeys api tokens sign out"),
    ("/api", "API reference", "fa-solid fa-book", "api mcp tools tokens json endpoints agents claude code"),
    (
        "/writing-pages",
        "Writing pages",
        "fa-solid fa-pen-nib",
        "docs pages markdown callouts badges cards diagrams agents claude code",
    ),
]
SETTINGS = [
    ("/admin/projects", "Projects", "fa-brands fa-git-alt", "repository repo git dbt directory branch"),
    (
        "/admin/connections",
        "Connections",
        "fa-solid fa-plug",
        "motherduck token service account organization database",
    ),
    (
        "/admin/users",
        "People",
        "fa-solid fa-users",
        "users accounts invite invites roles admin operator viewer email address",
    ),
    (
        "/admin/sign-in",
        "Sign-in",
        "fa-solid fa-right-to-bracket",
        "single sign-on sso oidc entra okta passkeys certificate identity provider",
    ),
    ("/admin/github", "GitHub", "fa-brands fa-github", "app webhook secret deliveries pull requests ci"),
    ("/admin/email", "Email", "fa-regular fa-envelope", "resend api key sender address alerts deliveries"),
    ("/admin/branding", "Branding", "fa-solid fa-palette", "instance name logo favicon accent color theme"),
    ("/admin/audit", "Audit log", "fa-solid fa-clock-rotate-left", "history changes who"),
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
            f"{s['environment_name']} docs",
            "fa-solid fa-book",
            f"documentation models metrics sources {s['project_name'] if several else ''}".strip(),
        )
        for s in sites
    ]


@router.get("/jump")
def jump(ctx: Viewer, docs: str = "") -> Response:
    """The menu's entries, as a fragment the dialog loads the first time it opens. On a docs page, `docs` is the
    site's path, and its entries come first."""
    admin = ctx.can("admin")
    docs_group = jump_entries(ctx, docs) if docs.startswith("/docs/") else None
    several = len(ctx.projects) > 1
    if not ctx.can("operator"):
        # Viewers have the dashboard, docs and their account; jobs, runs and environments are for operators.
        return ctx.render(
            "_jump.html",
            pages=[PAGES[0], *_docs_pages(ctx), *[p for p in PAGES if p[0] == "/account"]],
            settings=[],
            environments=[],
            jobs=[],
            several=several,
            docs=docs_group,
        )
    environments = ctx.conn.execute(
        "select e.name, e.slug, p.slug as project_slug, p.name as project_name"
        " from environments e join projects p on p.id = e.project_id order by p.name, e.name"
    ).fetchall()
    jobs = ctx.conn.execute(
        "select j.id, j.name, e.name as environment_name, p.name as project_name"
        " from jobs j join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " order by p.name, j.name"
    ).fetchall()
    return ctx.render(
        "_jump.html",
        pages=[PAGES[0], *_docs_pages(ctx), *PAGES[1:]],
        settings=SETTINGS if admin else [],
        environments=environments,
        jobs=jobs,
        several=several,
        docs=docs_group,
    )
