"""The docs' tools: what the docs site says about a project's models, columns, metrics and pages, as JSON.

They read the same build the docs pages are rendered from, and who may read which site is decided by the same code
(routes_docs): viewers the environments marked for them, operators and admins every environment's and open pull
requests' previews. A site that isn't the caller's to read looks as if it isn't there.
"""

from typing import Any

from duckbuild.api.registry import Call, ToolError, tool
from duckbuild.api.tools import PROJECT, _project, _url
from duckbuild.docs import site as docs_site
from duckbuild.docs.build import LAYERS
from duckbuild.docs.site import Site, chosen_meta, layer_rank
from duckbuild.web.routes_docs import may_read, readable_sites, site_url

TYPES = ["model", "metric", "source", "seed", "snapshot", "macro", "page"]
SITE = {
    "project": PROJECT,
    "environment": {
        "type": "string",
        "description": "The environment whose docs to read, by slug. Default production's, or the first there is.",
        "examples": ["prod"],
    },
    "pull_request": {
        "type": "integer",
        "description": "Read the preview for this open pull request instead, by its number. Not with a viewer's token.",
    },
}


def _site(call: Call) -> tuple[Site, dict[str, Any], dict[str, Any]]:
    """The site asked for, its environment, and the fields every result starts with."""
    project = _project(call, call.text("project"))
    slug, pr_number = call.text("environment"), call.number("pull_request", low=1)
    user = call.identity.user
    if slug is None and pr_number is None:
        found = readable_sites(call.conn, user, project["id"])[:1]
    else:
        found = call.conn.execute(
            "select d.*, e.slug as environment_slug, e.for_viewers, e.active from docs_sites d"
            " join environments e on e.id = d.environment_id where e.project_id = %(p)s"
            " and (%(env)s::text is null or e.slug = %(env)s) and d.pr_number is not distinct from %(pr)s::int"
            " order by e.production desc, lower(e.name)",
            {"p": project["id"], "env": slug, "pr": pr_number},
        ).fetchall()
        found = [row for row in found if may_read(user, row, pr_number)]
    if not found:
        where = f" for {slug}" if slug else ""
        where += f" for pull request #{pr_number}" if pr_number else ""
        raise ToolError("not_found", f"{project['name']} has no docs{where}.")
    row = found[0]
    build = call.settings.artifacts_dir / "docs" / str(row["environment_id"]) / row["build"]
    site = docs_site.load(build)
    if site is None:
        raise ToolError("unavailable", "These docs need rebuilding: the next run or docs refresh does it.")
    shown = call.conn.execute(
        "select docs_meta_keys, (select count(*) from projects) as projects from projects where id = %s",
        (project["id"],),
    ).fetchone()
    assert shown is not None
    base = site_url(shown["projects"], project["slug"], row["environment_slug"])
    env = {
        "base": _url(call, base + (f"pr-{pr_number}/" if pr_number else "")),
        "meta_keys": shown["docs_meta_keys"],
    }
    about = {"project": project["slug"], "environment": row["environment_slug"], "pull_request": pr_number}
    return site, env, about


@tool(
    "list_docs",
    "read",
    "List Docs",
    "What an environment's docs cover: its models, metrics, sources, seeds, snapshots and macros, and the project's"
    " hand-written pages, marts and metrics first, each with the start of its description. Search or filter them,"
    " then read one with get_docs_page.",
    {
        **SITE,
        "search": {
            "type": "string",
            "description": "Only those whose name, label or description contains this.",
            "examples": ["orders"],
        },
        "type": {"type": "string", "enum": TYPES, "description": "Only this type."},
        "layer": {"type": "string", "enum": list(LAYERS), "description": "Only models in this layer."},
        "limit": {"type": "integer", "description": "How many to return, 1 to 200. Default 50."},
        "offset": {
            "type": "integer",
            "description": "How many to skip, to get a later page: the next_offset of the page before. Default 0.",
        },
    },
    read_only=True,
    untrusted=("docs[].title", "docs[].description"),
    viewers=True,
)
def list_docs(call: Call) -> dict[str, Any]:
    kind, layer = call.text("type"), call.text("layer")
    if kind and kind not in TYPES:
        raise ToolError("invalid", f"type should be {', '.join(TYPES[:-1])} or {TYPES[-1]}.")
    if layer and layer not in LAYERS:
        raise ToolError("invalid", f"layer should be one of {', '.join(LAYERS)}.")
    limit, offset = call.number("limit", 50, 1, 200) or 50, call.number("offset", 0) or 0
    site, env, about = _site(call)
    docs = [
        {
            "title": r["title"],
            "name": r["name"],
            "type": r["kind"],
            "layer": r["layer"],
            "domain": r["domain"],
            "description": r["summary"],
            "status": r["result"]["status"] if r["result"] else None,
            "path": r["path"],
            "url": env["base"] + r["path"],
            # The whole description is searched, not only the start that's shown.
            "text": r["description"],
        }
        for r in sorted(site.resources, key=lambda r: (layer_rank(r), r["title"].lower()))
    ]
    docs += [
        {
            "title": view["title"],
            "name": None,
            "type": "page",
            "layer": None,
            "domain": None,
            "description": view.get("summary") or "",
            "status": None,
            "path": path,
            "url": env["base"] + path,
            "text": view.get("summary") or "",
        }
        for path, view in site.views.items()
        # The pages' own index, made up when the project has none, says nothing.
        if view["view"] == "page" and view.get("source")
    ]
    search = (call.text("search") or "").lower()
    found = [
        d
        for d in docs
        if kind in (None, d["type"])
        and layer in (None, d["layer"])
        and any(search in (d[k] or "").lower() for k in ("title", "name", "text"))
    ]
    page = [{k: v for k, v in d.items() if k != "text"} for d in found[offset : offset + limit]]
    return {
        **about,
        "built_at": site.rendered_at,
        "docs": page,
        "total": len(found),
        "next_offset": offset + limit if offset + limit < len(found) else None,
    }


def _ref(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": item["title"],
        "name": item.get("name"),
        "type": item.get("kind") or "metric",
        "path": item.get("path"),
    }


def _part(item: dict[str, Any]) -> dict[str, Any]:
    out = {k: item.get(k) for k in ("name", "label", "type")}
    return out | {"aggregation": item.get("agg"), "description_html": item.get("description_html") or ""}


def _meta(item: dict[str, Any], keys: str) -> dict[str, Any]:
    """The chosen meta, each group in a list as it's written: {name: [items]}."""
    return {
        k: v if isinstance(v, str) else [i if isinstance(i, str) else {i[0]: i[1]} for i in v]
        for k, v in chosen_meta(item, keys)
    }


def _test(test: dict[str, Any]) -> dict[str, Any]:
    return {"name": test["name"], "status": test["status"]}


@tool(
    "get_docs_page",
    "read",
    "Get a Docs Page",
    "One page of the docs, by its path from list_docs. A model, source, seed or snapshot: its description, columns"
    " with their types, descriptions and tests, what it's built from and used by, its semantic models and metrics,"
    " and its latest result. A metric: its definition, model and dimensions. A macro: its arguments. A hand-written"
    " page: its content. With include_code, its SQL too.",
    {
        **SITE,
        "path": {
            "type": "string",
            "description": "The page's path, from list_docs.",
            "examples": ["models/orders/"],
        },
        "include_code": {"type": "boolean", "description": "Whether to include its SQL. Default false."},
    },
    ("path",),
    read_only=True,
    untrusted=(
        "title",
        "description_html",
        "body_html",
        "meta",
        "columns[].description_html",
        "columns[].meta",
        "code",
        "compiled_code",
    ),
    viewers=True,
)
def get_docs_page(call: Call) -> dict[str, Any]:
    path = (call.text("path") or "").strip("/") + "/"
    site, env, about = _site(call)
    view = site.views.get(path)
    # The lineage page is a drawing: what each resource is built from is on its own page.
    if view is None or view["view"] == "lineage":
        raise ToolError("not_found", f"The docs have no page {path}. list_docs shows them.")
    url = env["base"] + path
    if view["view"] == "page":
        body = {"description_html": "", "body_html": view["body_html"]}
        return about | {
            "title": view["title"],
            "name": None,
            "type": "page",
            "path": path,
            **body,
            "url": url,
        }
    r = site.by_path[path]
    code = bool(call.args.get("include_code"))
    out = about | {
        "title": r["title"],
        "name": r["name"],
        "type": r["kind"],
        "path": path,
        "layer": r["layer"],
        "description_html": view["description_html"],
        "meta": _meta(view, env["meta_keys"]),
    }
    if view["view"] == "macro":
        out |= {
            "file": view["file"],
            "arguments": [{k: a[k] for k in ("name", "type", "description_html")} for a in view["arguments"]],
        }
        return out | ({"code": view["code"]} if code else {}) | {"url": url}
    result = r["result"]
    last = None
    if result:
        last = {k: result[k] for k in ("status", "finished_at", "seconds")}
        if call.identity.user["role"] != "viewer":
            last["run"] = result["run_number"]
    if view["view"] == "metric":
        return out | {
            "metric_type": view["type"],
            "domain": view["domain"],
            "measures": view["measures"],
            "filter": view["filter"],
            "model": _ref(view["model"]) if view["model"] else None,
            "built_from": [_ref(i) for i in view["inputs"]],
            "dimensions": [_part(d) for d in view["dimensions"]],
            "url": url,
        }
    rows = result["rows"] if result and result["rows"] is not None else view["row_count"]
    out |= {
        "last_result": last,
        "rows": int(rows) if rows is not None else None,
        **{k: view[k] for k in ("relation", "materialized", "loader", "tags", "file")},
        "columns": [
            {
                "name": c["name"],
                "type": c["type"],
                "description_html": c["description_html"],
                "meta": _meta(c, env["meta_keys"]),
                "tests": [_test(t) for t in c["tests"]],
            }
            for c in view["columns"]
        ],
        "tests": [_test(t) for t in view["table_tests"]],
        "semantic_models": [
            {
                "name": sm["name"],
                "description_html": sm["description_html"],
                **{k: [_part(p) for p in sm[k]] for k in ("entities", "dimensions", "measures")},
            }
            for sm in view["semantic_models"]
        ],
        "metrics": [_ref(m) for m in view["metrics"]],
        "built_from": [_ref(p) for p in view["parents"]],
        "used_by": [_ref(c) for c in view["children"]],
    }
    if code:
        out |= {"code": view["raw_code"], "compiled_code": view["compiled_code"]}
    return out | {"url": url}
