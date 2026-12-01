"""The docs sites: each environment's, and each pull request's preview, as pages of the app.

The worker builds a site after each run into <artifacts>/docs/<environment id>/<build>/ (see docs/build.py), and
docs_sites says which build each environment (and each preview) shows. Its pages are at /docs/<environment>/
while the instance has one project and /docs/<project>/<environment>/ once it has several, with a pull request's
preview at …/<environment>/pr-<number>/. Each page is rendered in the app's own layout from the build's data,
which is read once and kept in memory. Viewers read the docs of the environments marked for them; operators and
admins read every environment's, and pull request previews.
"""

import mimetypes
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import FileResponse, RedirectResponse, Response

from duckbuild import runs
from duckbuild.db import Conn
from duckbuild.docs import site as docs_site
from duckbuild.docs.site import GLYPHS, LAYER_FROM, TITLES, Site, layer_rank
from duckbuild.web.context import Ctx, LoginRequired, NotFound, Operator, Public, Viewer

router = APIRouter()

PREVIEW = re.compile(r"^pr-([1-9][0-9]{0,8})$")
# Prose from the repository is sanitized when the site is built; this is the second line, should anything get
# past that: only the app's own scripts run on a docs page.
PAGE_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:;"
    " font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'self'"
)
# A file from the pages directory (an image, a PDF) is shown as itself, sandboxed, so an SVG can't run a script.
ASSET_POLICY = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"
ASSET_CACHE = "private, max-age=300"
TYPES = {".csv": "text/csv; charset=utf-8", ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml"}
# How the reader last chose to color lineage graphs: by status (the default) or by layer. docs.js sets it.
GRAPH_COLOR_COOKIE = "duckbuild_graph_color"
# The overview shows this many marts and metrics before linking to the rest.
FEATURED = 12


def docs_root(ctx: Ctx) -> Path:
    return ctx.settings.artifacts_dir / "docs"


def site_url(projects: int, project_slug: str, environment_slug: str) -> str:
    return f"/docs/{environment_slug}/" if projects == 1 else f"/docs/{project_slug}/{environment_slug}/"


def readable_sites(conn: Conn, user: dict[str, Any], project_id: int | None = None) -> list[dict[str, Any]]:
    """The environments' own sites this person may read, newest render first within each project."""
    viewer = user["role"] == "viewer"
    return conn.execute(
        "select d.*, e.slug as environment_slug, e.name as environment_name, e.for_viewers,"
        " p.id as project_id, p.slug as project_slug, p.name as project_name"
        " from docs_sites d join environments e on e.id = d.environment_id join projects p on p.id = e.project_id"
        " where d.pr_number is null and (not %s or e.for_viewers)"
        " and (%s::bigint is null or p.id = %s::bigint)"
        " order by lower(p.name), e.for_viewers desc, lower(e.name)",
        (viewer, project_id, project_id),
    ).fetchall()


def _find(ctx: Ctx, segments: list[str]) -> tuple[dict[str, Any], int] | None:
    """The environment a docs path names, and how many segments named it."""
    query = (
        "select e.*, p.slug as project_slug, p.name as project_name from environments e"
        " join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s"
    )
    if len(segments) >= 2 and any(p["slug"] == segments[0] for p in ctx.projects):
        env = ctx.conn.execute(query, (segments[0], segments[1])).fetchone()
        if env:
            return env, 2
    if segments:
        rows = ctx.conn.execute(
            "select e.*, p.slug as project_slug, p.name as project_name from environments e"
            " join projects p on p.id = e.project_id where e.slug = %s",
            (segments[0],),
        ).fetchall()
        if len(rows) == 1:
            return rows[0], 1
        # The same slug in several projects: the one picked in the nav.
        picked = next((r for r in rows if ctx.project and r["project_id"] == ctx.project["id"]), None)
        if picked:
            return picked, 1
    return None


def _count_pages(items: list[dict[str, Any]]) -> int:
    return sum((1 if i["path"] else 0) + _count_pages(i["children"]) for i in items)


def _may_read(user: dict[str, Any], env: dict[str, Any], pr_number: int | None) -> bool:
    if user["role"] != "viewer":
        return True
    return env["for_viewers"] and pr_number is None


def _site(ctx: Ctx, path: str) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    """The site a path is in, its environment, the path inside the site, and the site's own URL.

    Raises NotFound for a site that doesn't exist or isn't the reader's to read, without saying which."""
    if ctx.user is None:
        raise LoginRequired(ctx.request.url.path)
    segments = path.split("/")
    found = _find(ctx, segments)
    if found is None:
        raise NotFound()
    env, used = found
    pr_number = None
    if len(segments) > used and (match := PREVIEW.match(segments[used])):
        pr_number = int(match.group(1))
        used += 1
    if not _may_read(ctx.user, env, pr_number):
        raise NotFound()
    row = ctx.conn.execute(
        "select * from docs_sites where environment_id = %s and pr_number is not distinct from %s",
        (env["id"], pr_number),
    ).fetchone()
    if row is None:
        raise NotFound()
    base = "/docs/" + "/".join(segments[:used]) + "/"
    return row, env, "/".join(segments[used:]), base


def _build_dir(ctx: Ctx, row: dict[str, Any]) -> Path:
    return docs_root(ctx) / str(row["environment_id"]) / row["build"]


def _load(ctx: Ctx, row: dict[str, Any]) -> Site:
    site = docs_site.load(_build_dir(ctx, row))
    if site is None:
        raise NotFound()
    return site


def _asset(ctx: Ctx, row: dict[str, Any], rest: str) -> Path | None:
    """A file from the pages directory that a path names. None for anything else, or outside the build."""
    parts = [p for p in rest.split("/") if p]
    if not parts or parts[0] != "pages" or any(p in (".", "..") or p.startswith(".") for p in parts):
        return None
    build = _build_dir(ctx, row)
    try:
        resolved = build.joinpath(*parts).resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_relative_to(build.resolve()) and resolved.is_file() else None


def open_previews(conn: Conn, project_id: int | None = None) -> list[dict[str, Any]]:
    """The docs previews of open pull requests, newest pull request first. Only operators and admins read these."""
    return conn.execute(
        "select d.*, e.slug as environment_slug, e.name as environment_name,"
        " p.slug as project_slug, p.name as project_name, pr.title, pr.url as pr_url"
        " from docs_sites d join environments e on e.id = d.environment_id join projects p on p.id = e.project_id"
        " join pull_requests pr on pr.project_id = p.id and pr.number = d.pr_number"
        " where pr.state = 'open' and (%s::bigint is null or p.id = %s::bigint)"
        " order by lower(p.name), d.pr_number desc, lower(e.name)",
        (project_id, project_id),
    ).fetchall()


def _pickers(ctx: Ctx, row: dict[str, Any], env: dict[str, Any], rest: str) -> list[dict[str, Any]]:
    """The other environments' docs in the same project, then, for operators and admins, the previews of its open
    pull requests, each at this same page where it has one."""
    assert ctx.user is not None
    several = len(ctx.projects)
    out = []
    for s in readable_sites(ctx.conn, ctx.user, env["project_id"]):
        url = site_url(several, s["project_slug"], s["environment_slug"])
        other = docs_site.load(_build_dir(ctx, s))
        if rest and other is not None and other.has(rest):
            url += rest
        current = s["environment_id"] == env["id"] and row["pr_number"] is None
        out.append({"name": s["environment_name"], "url": url, "current": current})
    if not ctx.can("operator"):
        return out
    previews = open_previews(ctx.conn, env["project_id"])
    # With previews from more than one environment, each says which it's of.
    named = len({p["environment_id"] for p in previews}) > 1
    for p in previews:
        url = site_url(several, p["project_slug"], p["environment_slug"]) + f"pr-{p['pr_number']}/"
        other = docs_site.load(_build_dir(ctx, p))
        if rest and other is not None and other.has(rest):
            url += rest
        out.append(
            {
                # Just the number: a title is too long for the menu, so it's the link's tooltip.
                "name": f"#{p['pr_number']}",
                "title": p["title"],
                "meta": p["environment_name"] if named else None,
                "url": url,
                "current": p["environment_id"] == env["id"] and row["pr_number"] == p["pr_number"],
                "group": "Pull requests",
            }
        )
    return out


def _sections(site: Site, tab: str) -> tuple[str, list[dict[str, Any]]]:
    """A tab's title and its sections, each a heading and the resources under it."""

    def by(rows: list[dict[str, Any]], key: str, last: str | None = None) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            groups[r[key] or ""].append(r)
        order = sorted(groups, key=lambda g: (g == last, g.lower()))
        return [{"title": g, "code": key == "group", "rows": groups[g]} for g in order]

    if tab == "models/":
        sections = []
        for layer in ("mart", "intermediate", "staging"):
            rows = site.of_layer(layer)
            if rows:
                sections.append(
                    {
                        "title": TITLES[layer],
                        "id": layer,
                        "rows": rows,
                        "folders": any(r["folder"] for r in rows),
                    }
                )
        return "Models", sections
    if tab == "metrics/":
        return "Metrics", by(site.of_kind("metric"), "domain", last="Other")
    kind = tab.removesuffix("s/")
    if kind in ("source", "seed", "snapshot", "macro"):
        return TITLES[kind], by(site.of_kind(kind), "group")
    raise NotFound()


@router.get("/docs")
@router.get("/docs/")
def docs_home(ctx: Viewer) -> Response:
    """Every docs site this person may read, and open pull requests' previews; with just one site, straight to it."""
    assert ctx.user is not None
    several = len(ctx.projects)
    sites = readable_sites(ctx.conn, ctx.user)
    for s in sites:
        s["url"] = site_url(several, s["project_slug"], s["environment_slug"])
    # Open pull requests' previews, for operators and admins.
    previews = open_previews(ctx.conn) if ctx.can("operator") else []
    for p in previews:
        p["url"] = site_url(several, p["project_slug"], p["environment_slug"]) + f"pr-{p['pr_number']}/"
    if len(sites) == 1 and not previews:
        return RedirectResponse(sites[0]["url"], status_code=303)
    return ctx.render("docs_home.html", sites=sites, previews=previews)


def jump_entries(ctx: Ctx, docs_path: str) -> dict[str, Any] | None:
    """The jump menu's entries for the docs site a page is in: marts and metrics first."""
    try:
        row, env, _, base = _site(ctx, docs_path.removeprefix("/docs/"))
        site = _load(ctx, row)
    except NotFound, LoginRequired:
        return None
    entries = []
    for r in sorted(site.resources, key=lambda r: (layer_rank(r), r["title"].lower())):
        kind = r["layer"] if r["kind"] == "model" and r["layer"] else r["kind"]
        hint = kind + (f" · {r['name']}" if r["label"] else "")
        entries.append(
            (base + r["path"], r["title"], GLYPHS.get(kind, GLYPHS["model"]), hint, r["group"] or "")
        )
    for path, view in site.views.items():
        if view["view"] == "page":
            entries.append((base + path, view["title"], GLYPHS["page"], "page", ""))
    title = f"{env['name']} docs" + (f" · pull request #{row['pr_number']}" if row["pr_number"] else "")
    return {"title": title, "entries": entries}


@router.post("/docs/{path:path}/rebuild")
def rebuild(path: str, ctx: Operator) -> Response:
    """Queue a `dbt parse` in the environment, which rebuilds its docs; a run already waiting there will."""
    assert ctx.user is not None
    row, env, rest, _ = _site(ctx, path + "/")
    if rest or row["pr_number"] is not None:
        raise NotFound()
    waiting = ctx.conn.execute(
        "select id from runs where environment_id = %s and status = 'queued' and kind = 'dbt'"
        " and pr_number is null order by id limit 1",
        (env["id"],),
    ).fetchone()
    run_id = (
        waiting["id"]
        if waiting
        else runs.enqueue(
            ctx.conn,
            environment_id=env["id"],
            steps=[["parse"]],
            trigger="manual",
            triggered_by=ctx.user["id"],
        )
    )
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.get("/docs/{path:path}")
def docs_page(path: str, ctx: Public) -> Response:
    if ctx.user is None:
        raise LoginRequired(ctx.request.url.path)
    row, env, rest, base = _site(ctx, path)
    asset = _asset(ctx, row, rest)
    if asset is not None:
        suffix = asset.suffix.lower()
        return FileResponse(
            asset,
            media_type=TYPES.get(suffix) or mimetypes.guess_type(asset.name)[0] or "application/octet-stream",
            headers={
                "Content-Security-Policy": ASSET_POLICY,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": ASSET_CACHE,
            },
        )
    site = docs_site.load(_build_dir(ctx, row))
    if site is None:
        # A build this version can't read: written by an earlier one, or gone from the volume. The next run that
        # writes a manifest replaces it.
        if not ctx.request.url.path.endswith("/") and rest == "":
            return RedirectResponse(base, status_code=308)
        if rest:
            return RedirectResponse(base, status_code=303)
        return ctx.render("docs/stale.html", env=env, docs_row=row, rebuild_url=base + "rebuild")
    if not ctx.request.url.path.endswith("/"):
        # A page's links inside its prose are relative to its own directory, so it needs its slash.
        if rest == "" or site.has(f"{rest}/"):
            return RedirectResponse(base + (f"{rest}/" if rest else ""), status_code=308)
        raise NotFound()

    common: dict[str, Any] = {
        "env": env,
        "docs_row": row,
        "site": site,
        "docs_base": base,
        "link": lambda p: base + (p or ""),
        "tabs": site.tabs(),
        "tab": rest,
        "here": rest,
        "pickers": _pickers(ctx, row, env, rest),
        "layer_from": LAYER_FROM,
        "graph_color": ctx.request.cookies.get(GRAPH_COLOR_COOKIE),
    }
    if rest == "":
        resources = site.resources
        marts = site.of_layer("mart")
        metrics = site.of_kind("metric")
        counts = [
            (f"models/#{layer}", TITLES[layer], len(site.of_layer(layer)))
            for layer in ("intermediate", "staging")
        ] + [(f"{k}s/", TITLES[k], len(site.of_kind(k))) for k in ("source", "seed", "snapshot", "macro")]
        # The hand-written pages lead: the top of their tree, as the pages' own navigation orders it.
        pages = [
            {
                "title": item["title"],
                "path": item["path"],
                "summary": site.views.get(item["path"], {}).get("summary"),
                "pages": _count_pages(item["children"]),
            }
            for item in site.data.get("tree") or []
            if item["path"]
        ]
        page_count = sum(1 for path, v in site.views.items() if v.get("view") == "page" and path != "pages/")
        response = ctx.render(
            "docs/overview.html",
            **common,
            pages=pages[:FEATURED],
            page_count=page_count,
            failing=[r for r in resources if r["status"] == "danger"],
            marts=marts[:FEATURED],
            mart_count=len(marts),
            metrics=sorted(
                metrics, key=lambda m: (m["domain"] == "Other", m["domain"].lower(), m["title"].lower())
            )[:FEATURED],
            metric_count=len(metrics),
            counts=[c for c in counts if c[2]],
        )
    elif rest in {t[0] for t in site.tabs()} and rest not in site.views:
        title, sections = _sections(site, rest)
        response = ctx.render("docs/list.html", **common, title=title, sections=sections, list_kind=rest)
    elif rest in site.views:
        view = site.views[rest]
        r = site.by_path.get(rest)
        if view["view"] == "page":
            common["tab"] = "pages/"
        elif r and r["kind"] == "model":
            common["tab"] = "models/"
        elif r:
            common["tab"] = f"{r['kind']}s/"
        trail = [(c["title"], base + c["path"]) for c in view.get("crumbs") or []]
        response = ctx.render(f"docs/{view['view']}.html", **common, r=r, v=view, trail=trail)
    else:
        raise NotFound()
    response.headers["Content-Security-Policy"] = PAGE_POLICY
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
