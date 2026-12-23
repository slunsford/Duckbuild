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

from duckbuild import tasks
from duckbuild.db import Conn
from duckbuild.docs import site as docs_site
from duckbuild.docs.build import LAYERS
from duckbuild.docs.site import (
    GLYPHS,
    LAYER_FROM,
    LAYER_PATHS,
    TITLES,
    Site,
    chosen_meta,
    folders,
    layer_rank,
    meta_label,
    split_keys,
)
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


def docs_title(
    project_name: str, environment_name: str, production: bool, pr_number: int | None = None
) -> str:
    """A site's name: the project's alone for its production ("Atlas Docs"), with the environment for the others
    ("Atlas Docs · Staging"), and a pull request's preview by its number ("Atlas Docs · #3")."""
    if pr_number:
        return f"{project_name} Docs · #{pr_number}"
    return f"{project_name} Docs" if production else f"{project_name} Docs · {environment_name}"


def site_url(projects: int, project_slug: str, environment_slug: str) -> str:
    return f"/docs/{environment_slug}/" if projects == 1 else f"/docs/{project_slug}/{environment_slug}/"


def readable_sites(conn: Conn, user: dict[str, Any], project_id: int | None = None) -> list[dict[str, Any]]:
    """The environments' own sites this person may read: within each project, its production first, then those
    marked for viewers, then by name."""
    viewer = user["role"] == "viewer"
    return conn.execute(
        "select d.*, e.slug as environment_slug, e.name as environment_name, e.for_viewers, e.production,"
        " p.id as project_id, p.slug as project_slug, p.name as project_name"
        " from docs_sites d join environments e on e.id = d.environment_id join projects p on p.id = e.project_id"
        " where d.pr_number is null and e.active and (not %s or e.for_viewers)"
        " and (%s::bigint is null or p.id = %s::bigint)"
        " order by lower(p.name), e.production desc, e.for_viewers desc, lower(e.name)",
        (viewer, project_id, project_id),
    ).fetchall()


def _find(ctx: Ctx, segments: list[str]) -> tuple[dict[str, Any], int] | None:
    """The environment a docs path names, and how many segments named it."""
    query = (
        "select e.*, p.slug as project_slug, p.name as project_name, p.docs_meta_keys from environments e"
        " join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s"
    )
    if len(segments) >= 2 and any(p["slug"] == segments[0] for p in ctx.projects):
        env = ctx.conn.execute(query, (segments[0], segments[1])).fetchone()
        if env:
            return env, 2
    if segments:
        rows = ctx.conn.execute(
            "select e.*, p.slug as project_slug, p.name as project_name, p.docs_meta_keys from environments e"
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


def may_read(user: dict[str, Any], env: dict[str, Any], pr_number: int | None) -> bool:
    if user["role"] != "viewer":
        return True
    # An inactive environment's docs are only for those who can open the environment itself.
    return env["for_viewers"] and env["active"] and pr_number is None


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
    if not may_read(ctx.user, env, pr_number):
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
        " where pr.state = 'open' and e.active and (%s::bigint is null or p.id = %s::bigint)"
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
                "group": "Pull Requests",
            }
        )
    return out


def _list(site: Site, path: str) -> dict[str, Any]:
    """A list page: its title, and its sections, each a heading and what's under it. A layer's sections are its
    folders and metrics' their domains, each split by the model the metrics are built on; both are shown as cards.
    So are all models, by layer and then folder. The other kinds are tables, by their group."""
    layer = next((layer for layer, p in LAYER_PATHS.items() if p == path), None)
    if layer:
        return {"title": TITLES[layer], "cards": True} | folders(site.of_layer(layer), "folder")
    if path == "metrics/":
        # Every metric has a domain ("Other" when its meta names none), so none are loose.
        grouped = folders(site.of_kind("metric"), "domain", last="Other")
        for section in grouped["folders"]:
            by_model: dict[str, list[dict[str, Any]]] = {}
            for m in section["rows"]:
                model = site.views.get(m["path"], {}).get("model") or {}
                by_model.setdefault(model.get("title") or "", []).append(m)
            section["models"] = [
                {"title": t, "rows": by_model[t]}
                for t in sorted(by_model, key=lambda t: (t == "", t.lower()))
            ]
        return {"title": TITLES["metric"], "cards": True, "metrics": True} | grouped
    if path == "models/":
        layers = [
            {"title": TITLES[name], "count": len(rows)} | folders(rows, "folder")
            for name in LAYERS
            if (rows := site.of_layer(name))
        ]
        return {"title": TITLES["model"], "cards": True, "layers": layers}
    kind = path.removesuffix("s/")
    if kind not in ("source", "seed", "snapshot", "macro"):
        raise NotFound()
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in site.of_kind(kind):
        groups[r["group"] or ""].append(r)
    return {
        "title": TITLES[kind],
        "cards": False,
        "tables": [{"title": g, "rows": groups[g]} for g in sorted(groups, key=str.lower)],
    }


@router.get("/docs")
@router.get("/docs/")
def docs_home(ctx: Viewer) -> Response:
    """Docs opens a site: the current project's production, else the first this person may read there, else the
    first anywhere. The others, and open pull requests' previews, are in each site's picker."""
    assert ctx.user is not None
    sites = readable_sites(ctx.conn, ctx.user)
    here = [s for s in sites if ctx.project and s["project_id"] == ctx.project["id"]]
    site = (here or sites or [None])[0]
    if site is None:
        return ctx.render("docs_home.html")
    return RedirectResponse(
        site_url(len(ctx.projects), site["project_slug"], site["environment_slug"]), status_code=303
    )


def palette_entries(ctx: Ctx, docs_path: str) -> dict[str, Any] | None:
    """The command palette's entries for the docs site a page is in: marts and metrics first."""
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
    title = docs_title(env["project_name"], env["name"], env["production"], row["pr_number"])
    return {"title": title, "entries": entries}


@router.post("/docs/{path:path}/rebuild")
def rebuild(path: str, ctx: Operator) -> Response:
    """Queue a docs refresh in the environment; a refresh or a run already waiting there will do instead. The reader
    stays on the docs, where the button shows it going (docs/_refresh.html)."""
    assert ctx.user is not None
    env, base = _refreshable(ctx, path)
    refreshing = tasks.refresh_docs(ctx.conn, env["id"], "manual", ctx.user["id"])
    if ctx.request.headers.get("HX-Request"):
        return ctx.render("docs/_refresh.html", refresh_url=base + "rebuild", refreshing=refreshing)
    return RedirectResponse(base, status_code=303)


@router.get("/docs/{path:path}/rebuild")
def rebuild_status(path: str, ctx: Operator, task: int | None = None, run: int | None = None) -> Response:
    """How the refresh a button is showing is going: nothing new while it's going, a reload once the docs are built,
    or the button again with a way to see what went wrong."""
    env, base = _refreshable(ctx, path)
    what, id = ("task", task) if task is not None else ("run", run)
    status = tasks.status(ctx.conn, env["id"], what, id) if id is not None else None
    if id is None or status is None:
        raise NotFound()
    if status not in tasks.FINISHED:
        return Response(status_code=204)
    # A run that failed rebuilds the docs too, since its manifest is whole.
    if status == "success" or (what == "run" and status == "failed"):
        return Response(headers={"HX-Refresh": "true"})
    return ctx.render(
        "docs/_refresh.html", refresh_url=base + "rebuild", refresh_failed=tasks.page(ctx.conn, what, id)
    )


def _refresh(ctx: Ctx, env: dict[str, Any], base: str) -> dict[str, Any]:
    """What the Refresh Docs button needs, turning already if a refresh is going."""
    return {"refresh_url": base + "rebuild", "refreshing": tasks.docs_refreshing(ctx.conn, env["id"])}


def _refreshable(ctx: Ctx, path: str) -> tuple[dict[str, Any], str]:
    """The environment whose own site `path` is, and the site's URL. A preview is rebuilt by its pull request."""
    row, env, rest, base = _site(ctx, path + "/")
    if rest or row["pr_number"] is not None:
        raise NotFound()
    return env, base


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
        return ctx.render("docs/stale.html", env=env, docs_row=row, **_refresh(ctx, env, base))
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
        "here": rest,
        "site_nav": site.nav,
        "layer_paths": LAYER_PATHS,
        "glyphs": GLYPHS,
        "pickers": _pickers(ctx, row, env, rest),
        "layer_from": LAYER_FROM,
        "graph_color": ctx.request.cookies.get(GRAPH_COLOR_COOKIE),
    }
    if rest == "":
        resources = site.resources
        marts = site.of_layer("mart")
        metrics = site.of_kind("metric")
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
            **_refresh(ctx, env, base),
            pages=pages[:FEATURED],
            page_count=page_count,
            failing=[r for r in resources if r["status"] == "danger"],
            marts=marts[:FEATURED],
            mart_count=len(marts),
            metrics=sorted(
                metrics, key=lambda m: (m["domain"] == "Other", m["domain"].lower(), m["title"].lower())
            )[:FEATURED],
            metric_count=len(metrics),
            # What isn't featured above: the other layers, then the other kinds.
            counts=[
                (g["path"], g["title"], g["count"])
                for g in site.nav["groups"]
                if g["path"] not in ("marts/", "metrics/")
            ]
            + [(path, title, count) for path, title, count, _ in site.nav["more"]],
        )
    elif rest in site.lists() and rest not in site.views:
        page = _list(site, rest)
        template = "docs/cards.html" if page["cards"] else "docs/list.html"
        response = ctx.render(template, **common, page=page, list_kind=rest)
    elif rest in site.views:
        view = site.views[rest]
        r = site.by_path.get(rest)
        trail = [(c["title"], base + c["path"]) for c in view.get("crumbs") or []]
        shown = env["docs_meta_keys"]
        # A column's keys are columns of the table, each there only when a column of this resource sets it.
        by_column = [dict(chosen_meta(c, shown)) for c in view.get("columns") or []]
        response = ctx.render(
            f"docs/{view['view']}.html",
            **common,
            r=r,
            v=view,
            trail=trail,
            meta=[(meta_label(k), text) for k, text in chosen_meta(view, shown)],
            column_meta=by_column,
            column_keys=[(k, meta_label(k)) for k in split_keys(shown) if any(k in m for m in by_column)],
        )
    else:
        raise NotFound()
    response.headers["Content-Security-Policy"] = PAGE_POLICY
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
