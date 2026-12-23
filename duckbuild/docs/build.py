"""Preparing an environment's docs after a run.

The worker calls `build_site` with the run's manifest (and catalog, when a step wrote one), the latest result for
each node, and the checkout's pages directory. Everything the pages show is worked out here, once per run, and
written as one site.json beside the files the hand-written pages refer to. The web app reads that file and
renders each page in its own layout, so a page costs a template and nothing else.

Prose (descriptions and hand-written pages) is sanitized here, and its links are written relative to the page it
appears on, so they work wherever the site is served: /docs/prod/, /docs/analytics/prod/, or a preview.
"""

import json
import posixpath
import re
import shutil
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from duckbuild.docs import content, graph

FORMAT = 5
KINDS = ("model", "source", "seed", "snapshot", "metric", "macro")
# What the project's lineage page shows. Metrics hang off semantic models and have their own graphs.
LINEAGE_KINDS = ("model", "source", "seed", "snapshot")
# A model's layer, from the top: what people should reach for first.
LAYERS = ("mart", "intermediate", "staging")
# What a graph colored by layer tells apart, in its legend's order: first the way data flows, then the rest.
GRAPH_GROUPS = (
    "source",
    "staging",
    "intermediate",
    "mart",
    "semantic_model",
    "metric",
    "seed",
    "snapshot",
    "other",
)
LAYER_FOLDERS = {
    "marts": "mart",
    "mart": "mart",
    "reporting": "mart",
    "reports": "mart",
    "presentation": "mart",
    "intermediate": "intermediate",
    "int": "intermediate",
    "staging": "staging",
    "stg": "staging",
    "stage": "staging",
    "base": "staging",
}
LAYER_PREFIXES = (
    ("stg_", "staging"),
    ("base_", "staging"),
    ("int_", "intermediate"),
    ("fct_", "mart"),
    ("fact_", "mart"),
    ("dim_", "mart"),
    ("mart_", "mart"),
    ("rpt_", "mart"),
    ("agg_", "mart"),
)
PAGE_SUFFIXES = {".md", ".markdown", ".html", ".htm"}
# Files a page can refer to. Nothing that a browser would run: no scripts, stylesheets or HTML.
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".pdf", ".csv", ".txt"}
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PAGES = 2000
BODY = re.compile(r"<body[^>]*>(.*)</body>", re.S | re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
GOOD = {"success", "pass", "no-op"}
BAD = {"error", "fail", "runtime error"}


@dataclass
class Inputs:
    manifest: dict[str, Any]
    # The latest result per node: {unique_id: {"status", "finished_at", "rows", "execution_time", "run_number"}}.
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    catalog: dict[str, Any] | None = None
    pages_dir: Path | None = None
    git_sha: str | None = None
    git_ref: str | None = None
    rendered_at: datetime | None = None


@dataclass
class Resource:
    kind: str
    unique_id: str
    name: str
    path: str  # The page's directory in the site, e.g. "models/orders/".
    node: dict[str, Any]
    label: str | None = None
    group: str = ""
    package: str = ""
    layer: str | None = None  # A model's: mart, intermediate or staging.
    layer_from: str | None = None  # How that was worked out: meta, folder, name or lineage.

    @property
    def title(self) -> str:
        return self.label or self.name


@dataclass
class Page:
    source: str  # Its path in the pages directory, e.g. "onboarding/metrics.md".
    path: str  # Its directory in the site.
    title: str
    order: float
    html: str = ""
    description: str | None = None  # The front matter's, shown under the title.
    contents: list[dict[str, str]] = field(default_factory=list)  # Its second-level headings: id and title.


@dataclass
class Built:
    pages: int
    broken_links: list[dict[str, str]]


# What's in the manifest


def _group(node: dict[str, Any], kind: str) -> str:
    """The folder a node is listed under: its file's directory below models/, seeds/ and so on."""
    if kind == "source":
        return node.get("source_name") or ""
    file = PurePosixPath(node.get("original_file_path") or "")
    parts = file.parent.parts
    if parts and parts[0] in ("models", "seeds", "snapshots", "macros"):
        parts = parts[1:]
    return "/".join(parts)


def resources_of(manifest: dict[str, Any]) -> list[Resource]:
    root = (manifest.get("metadata") or {}).get("project_name")
    found: list[Resource] = []
    for uid, node in (manifest.get("nodes") or {}).items():
        kind = node.get("resource_type") or uid.split(".", 1)[0]
        if kind in ("model", "seed", "snapshot"):
            found.append(
                Resource(kind, uid, node.get("name") or uid, "", node, package=node.get("package_name") or "")
            )
    for uid, node in (manifest.get("sources") or {}).items():
        name = f"{node.get('source_name')}.{node.get('name')}"
        found.append(Resource("source", uid, name, "", node, package=node.get("package_name") or ""))
    for uid, node in (manifest.get("metrics") or {}).items():
        found.append(
            Resource("metric", uid, node.get("name") or uid, "", node, label=node.get("label") or None)
        )
    for uid, node in (manifest.get("macros") or {}).items():
        # The project's own macros. dbt's and the adapter's are hundreds of internals nobody looks up here.
        if root and node.get("package_name") == root:
            found.append(Resource("macro", uid, node.get("name") or uid, "", node, package=root))
    # A name used twice in one kind (a package's model and the project's) gets its package in its path.
    seen: dict[tuple[str, str], int] = defaultdict(int)
    for r in found:
        seen[(r.kind, r.name)] += 1
    for r in found:
        key = r.name if seen[(r.kind, r.name)] == 1 else f"{r.package}.{r.name}"
        r.path = f"{r.kind}s/{_safe_segment(key)}/"  # Under its kind's list, e.g. "seeds/".
        r.group = _group(r.node, r.kind)
    return sorted(found, key=lambda r: (KINDS.index(r.kind), r.group, r.title.lower()))


def _safe_segment(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", name) or "_"


# Words whose spelling the project's prose rarely settles: dbt is lowercase even at the start of a sentence, and
# an acronym may only ever be written in a folder's name.
KNOWN = (
    "dbt ID IDs UUID PK FK API URL URLs SQL CSV JSON XML HTML PDF ETL ELT PII PHI GDPR CCPA HIPAA SLA SLAs GA4 CRM ERP"
    " KPI KPIs ROI SKU SKUs UTM SEO PPC GL AR AP HR QA UI UX YTD MTD QTD B2B B2C"
)
KNOWN_SPELLINGS = {w.lower(): w for w in KNOWN.split()}
# Lowercase in a title, unless first or last.
MINOR = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs"}
WORD = re.compile(r"(?<![\w.])[A-Za-z][A-Za-z0-9]*(?![\w.])")


def spellings(manifest: dict[str, Any]) -> dict[str, str]:
    """How the project writes the words it spells its own way (MyCompany, GA4), from its descriptions and labels,
    by their lowercase. A word written more often in lowercase than its own way is an ordinary word, and a dbt name
    such as stg_orders isn't prose, so neither counts."""
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    def read(text: Any) -> None:
        if isinstance(text, str):
            for word in WORD.findall(text):
                counts[word.lower()][word] += 1

    for section in ("nodes", "sources", "metrics", "semantic_models", "exposures", "saved_queries", "docs"):
        for node in (manifest.get(section) or {}).values():
            for key in ("description", "label", "block_contents", "source_description"):
                read(node.get(key))
            for column in (node.get("columns") or {}).values():
                read(column.get("description"))
    found: dict[str, str] = {}
    for lower, ways in counts.items():
        own = max(
            (w for w in ways if w != lower and w != w.capitalize()), key=lambda w: (ways[w], w), default=None
        )
        if own and ways[own] > ways.get(lower, 0) and ways[own] >= ways.get(lower.capitalize(), 0):
            found[lower] = own
    return found


def title_case(words: list[str], spelled: dict[str, str] | None = None) -> str:
    """Words from a name as a title. A word with capitals keeps them; an acronym, or a word the project spells its
    own way (`spelled`, from `spellings`), is spelled that way."""
    out = []
    for i, w in enumerate(words):
        lower = w.lower()
        if w != lower:
            out.append(w)
        elif known := KNOWN_SPELLINGS.get(lower) or (spelled or {}).get(lower):
            out.append(known)
        else:
            out.append(w if w in MINOR and 0 < i < len(words) - 1 else w.capitalize())
    return " ".join(out)


def folder_title(folder: str, spelled: dict[str, str] | None = None) -> str:
    """A folder's name as a heading: finance/job_cost is Finance / Job Cost, and a word the project spells its
    own way (`spelled`, from `spellings`) is spelled that way. A name with capitals is kept as it is."""
    return " / ".join(
        part if part != part.lower() else title_case([w for w in re.split(r"[_\-\s]+", part) if w], spelled)
        for part in folder.split("/")
    )


def _folder(r: Resource) -> str:
    """Where a resource sits below its layer's own folder: "finance" for marts/finance, nothing for marts itself."""
    parts = r.group.split("/")
    return "/".join(parts[1:] if r.layer and parts[0].lower() in LAYER_FOLDERS else parts)


def _domain(metric: dict[str, Any], model: Resource | None, spelled: dict[str, str] | None = None) -> str:
    """A metric's domain: the one its meta sets, else the folder of the model it's built on, else Other."""
    for meta in ((metric.get("config") or {}).get("meta") or {}, metric.get("meta") or {}):
        if isinstance(meta.get("domain"), str) and meta["domain"].strip():
            return meta["domain"].strip()
    folder = _folder(model) if model else ""
    return folder_title(folder, spelled) if folder else "Other"


def _test_label(test: dict[str, Any], by_uid: dict[str, Resource]) -> str:
    meta = test.get("test_metadata") or {}
    name = meta.get("name")
    if not name:
        return test.get("name") or "test"
    kwargs = meta.get("kwargs") or {}
    if name == "relationships" and isinstance(kwargs.get("to"), str):
        target = re.search(r"ref\(['\"]([^'\"]+)['\"]\)", kwargs["to"])
        return f"relationships → {target.group(1) if target else kwargs['to']}"
    if name == "accepted_values" and isinstance(kwargs.get("values"), list):
        values = ", ".join(str(v) for v in kwargs["values"][:6])
        return f"accepted_values ({values}{', …' if len(kwargs['values']) > 6 else ''})"
    return name


# Hand-written pages


def _page_target(source: str) -> str:
    """The site directory a page's file renders to. A top-level index is the Pages tab's own page."""
    stem = PurePosixPath(source).with_suffix("")
    if stem.name == "index":
        folder = str(stem.parent)
        return "pages/" if folder == "." else f"pages/{folder}/"
    return f"pages/{stem}/"


def collect_pages(pages_dir: Path | None) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]]]:
    """The pages directory's pages and assets, by their path inside it.

    Symbolic links are skipped, and so is anything hidden or too big, so a repository can't publish a file
    from outside the directory (or the worker's own disk) by linking to it.
    """
    pages: list[tuple[str, Path]] = []
    assets: list[tuple[str, Path]] = []
    if pages_dir is None or not pages_dir.is_dir() or pages_dir.is_symlink():
        return pages, assets
    root = pages_dir.resolve()

    def walk(directory: Path) -> Iterable[Path]:
        for entry in sorted(directory.iterdir()):
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if entry.is_dir():
                yield from walk(entry)
            elif entry.is_file():
                yield entry

    for file in walk(pages_dir):
        if not file.resolve().is_relative_to(root) or file.stat().st_size > MAX_FILE_BYTES:
            continue
        rel = file.relative_to(pages_dir).as_posix()
        suffix = file.suffix.lower()
        if suffix in PAGE_SUFFIXES and len(pages) < MAX_PAGES:
            pages.append((rel, file))
        elif suffix in ASSET_SUFFIXES:
            assets.append((rel, file))
    return pages, assets


class Linker:
    """Resolves links in hand-written content to paths in the site, and records the ones that go nowhere."""

    def __init__(self, resources: list[Resource], pages: dict[str, str], assets: set[str]):
        self.by_name: dict[tuple[str, str], Resource] = {}
        for r in resources:
            self.by_name.setdefault((r.kind, r.name), r)
            self.by_name.setdefault((r.kind, f"{r.package}.{r.name}"), r)
        self.pages = pages  # source path -> site directory
        self.folders = {
            str(PurePosixPath(src).parent): path
            for src, path in pages.items()
            if PurePosixPath(src).stem == "index"
        }
        self.assets = assets
        self.broken: list[dict[str, str]] = []

    def resource(self, kind: str, name: str) -> Resource | None:
        kinds = content.RESOURCE_KINDS if kind == "wiki" else (kind,)
        return next((self.by_name[k, name] for k in kinds if (k, name) in self.by_name), None)

    def rewriter(self, page_source: str | None, here: str):
        """A rewriter for content that appears at site directory `here`. `page_source` is the file it came from,
        for resolving relative links; descriptions from YAML have none."""
        base = str(PurePosixPath(page_source).parent) if page_source else None

        def rewrite(attr: str, value: str) -> str | None:
            value = value.strip()
            if not value or value.startswith(("#", "/")) or content.is_external(value):
                return value
            parts = urlsplit(value)
            suffix = (f"?{parts.query}" if parts.query else "") + (
                f"#{parts.fragment}" if parts.fragment else ""
            )
            if parts.scheme in content.RESOURCE_SCHEMES:
                found = self.resource(parts.scheme, unquote(parts.path))
                if found is None:
                    if parts.scheme == "wiki":
                        self._broken(page_source, f"[[{unquote(parts.path)}]]")
                        return None
                    self._broken(page_source, value)
                    return value
                return content.relative(here, found.path) + suffix
            if base is None:
                return value
            target = posixpath.normpath(posixpath.join(base, unquote(parts.path)))
            if target.startswith("../") or target == "..":
                self._broken(page_source, value)
                return value
            target = "" if target == "." else target
            if target in self.pages:
                return content.relative(here, self.pages[target]) + suffix
            folder = self.folders.get(target.rstrip("/") or ".")
            if folder is not None:
                return content.relative(here, folder) + suffix
            if target in self.assets:
                return content.relative(here, f"pages/{target}") + suffix
            self._broken(page_source, value)
            return value

        return rewrite

    def _broken(self, page: str | None, link: str) -> None:
        if page is not None and {"page": page, "link": link} not in self.broken:
            self.broken.append({"page": page, "link": link})


def read_page(source: str, file: Path, linker: Linker, spelled: dict[str, str] | None = None) -> Page:
    text = file.read_text(errors="replace")
    meta, body = content.front_matter(text)
    here = _page_target(source)
    rewrite = linker.rewriter(source, here)
    if file.suffix.lower() in (".md", ".markdown"):
        html = content.markdown(body, rewrite)
        fallback_title = None
    else:
        title_match = TITLE.search(body)
        fallback_title = unescape(content.TAG.sub("", title_match.group(1))).strip() if title_match else None
        inner = BODY.search(body)
        html = content.sanitize(inner.group(1) if inner else body, rewrite)
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        stem = PurePosixPath(source).with_suffix("")
        name = stem.parent.name if stem.name == "index" else stem.name
        title = content.first_heading(html) or fallback_title or folder_title(name.lower(), spelled)
    order = meta.get("order")
    description = meta.get("description")
    html, contents = content.anchor_headings(html)
    return Page(
        source=source,
        path=here,
        title=title.strip(),
        order=float(order) if isinstance(order, int | float) else float("inf"),
        html=html,
        description=description.strip() or None if isinstance(description, str) else None,
        contents=contents,
    )


def page_tree(pages: list[Page], spelled: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """The pages as navigation: top-level pages, then folders with their pages, each ordered by `order` then title."""
    root: dict[str, Any] = {"title": "", "path": None, "children": {}, "pages": [], "order": float("inf")}
    for page in pages:
        if page.path == "pages/":
            continue  # The top-level index is the Pages tab itself.
        folders = PurePosixPath(page.source).parent.parts
        node = root
        for depth, part in enumerate(folders, start=1):
            node = node["children"].setdefault(
                part,
                {
                    "title": folder_title(part.lower(), spelled),
                    "path": None,
                    "prefix": f"pages/{'/'.join(folders[:depth])}/",
                    "children": {},
                    "pages": [],
                    "order": float("inf"),
                },
            )
        if PurePosixPath(page.source).stem == "index":
            node["title"], node["path"], node["order"] = page.title, page.path, page.order
        else:
            node["pages"].append(page)

    def flatten(node: dict[str, Any]) -> list[dict[str, Any]]:
        items = [
            {"title": p.title, "path": p.path, "prefix": p.path, "order": p.order, "children": []}
            for p in node["pages"]
        ]
        items += [
            {
                "title": child["title"],
                "path": child["path"],
                "prefix": child["prefix"],
                "order": child["order"],
                "children": flatten(child),
            }
            for child in node["children"].values()
        ]
        return sorted(items, key=lambda i: (i["order"], i["title"].lower()))

    return flatten(root)


# Layers


def layer_of(r: Resource, parents: list[str], children: list[str]) -> tuple[str, str] | tuple[None, None]:
    """A model's layer and how it was worked out: set in its meta, then its folder, its name, its lineage.

    By lineage, a model built only from sources and seeds is staging; one that semantic models, metrics or
    exposures use, or that nothing else is built from, is a mart; anything between is intermediate."""
    if r.kind != "model":
        return None, None
    node = r.node
    for meta in ((node.get("config") or {}).get("meta") or {}, node.get("meta") or {}):
        value = meta.get("layer")
        if isinstance(value, str):
            value = value.strip().lower().removesuffix("s")
            if value in ("mart", "intermediate", "staging"):
                return value, "meta"
    for part in PurePosixPath(node.get("original_file_path") or "").parent.parts[1:]:
        if part.lower() in LAYER_FOLDERS:
            return LAYER_FOLDERS[part.lower()], "folder"
    name = r.name.lower()
    for prefix, layer in LAYER_PREFIXES:
        if name.startswith(prefix):
            return layer, "name"
    kinds = {c.split(".", 1)[0] for c in children}
    if kinds & {"semantic_model", "metric", "exposure", "saved_query"}:
        return "mart", "lineage"
    if not {p.split(".", 1)[0] for p in parents} & {"model", "snapshot"}:
        return "staging", "lineage"
    if "model" not in kinds:
        return "mart", "lineage"
    return "intermediate", "lineage"


# The site


def status_class(status: str | None) -> str:
    if status in GOOD:
        return "ok"
    if status in BAD:
        return "danger"
    if status == "warn":
        return "warn"
    return "muted"


def meta_of(item: dict[str, Any]) -> list[list[Any]]:
    """Everything a resource's or column's meta sets, as [key, value] pairs, for the site to show the keys its project
    chose. A value is text, or a list whose items are texts or groups, each a [name, texts] pair. Pairs and not
    mappings, so a key's name never decides how site.py reads its value back."""
    merged = {**(item.get("meta") or {}), **((item.get("config") or {}).get("meta") or {})}
    out: list[list[Any]] = []
    for key, value in merged.items():
        shown = _meta_value(value)
        if shown:
            out.append([str(key), shown])
    return out


def _meta_value(value: Any) -> str | list[Any]:
    if _is_groups(value):
        value = [value]
    if not isinstance(value, list):
        return _meta_text(value)
    out: list[Any] = []
    for v in value:
        if _is_groups(v):
            out += [[str(name), [t for i in items if (t := _meta_text(i))]] for name, items in v.items()]
        elif text := _meta_text(v):
            out.append(text)
    return out


def _is_groups(value: Any) -> bool:
    """Whether a value is lists by name, such as the columns under each source: {shop.orders: [order_id, quantity]}."""
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(v, list) and not any(isinstance(i, dict | list) for i in v) for v in value.values()
        )
    )


def _meta_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return json.dumps(value) if isinstance(value, dict | list) else str(value).strip()


def _result(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not result:
        return None
    finished = result.get("finished_at")
    return {
        "status": result.get("status"),
        "finished_at": finished.isoformat() if isinstance(finished, datetime) else finished,
        "rows": result.get("rows"),
        "seconds": result.get("execution_time"),
        "run_number": result.get("run_number"),
    }


def build_site(inputs: Inputs, out_dir: Path) -> Built:
    """Write the site's data and files into `out_dir`, which must not exist yet."""
    out_dir.mkdir(parents=True)
    manifest = inputs.manifest
    all_resources = resources_of(manifest)
    spelled = spellings(manifest)
    by_uid = {r.unique_id: r for r in all_resources}

    parent_map: dict[str, list[str]] = manifest.get("parent_map") or {}
    if not parent_map:
        for section in ("nodes", "sources", "metrics", "semantic_models", "exposures", "saved_queries"):
            for uid, n in (manifest.get(section) or {}).items():
                parent_map[uid] = list((n.get("depends_on") or {}).get("nodes") or [])
    child_map: dict[str, list[str]] = manifest.get("child_map") or {}
    if not child_map:
        child_map = defaultdict(list)
        for uid, ps in parent_map.items():
            for p in ps:
                child_map[p].append(uid)
    # Names for what a graph shows that has no page of its own: semantic models, exposures, saved queries.
    other_names = {
        uid: n.get("label") or n.get("name") or uid
        for section in ("semantic_models", "exposures", "saved_queries")
        for uid, n in (manifest.get(section) or {}).items()
    }
    for r in all_resources:
        r.layer, r.layer_from = layer_of(
            r,
            parent_map.get(r.unique_id) or [],
            [c for c in child_map.get(r.unique_id) or [] if not c.startswith(("test.", "unit_test."))],
        )

    page_files, asset_files = collect_pages(inputs.pages_dir)
    linker = Linker(
        all_resources,
        {source: _page_target(source) for source, _ in page_files},
        {source for source, _ in asset_files},
    )
    pages = [read_page(source, file, linker, spelled) for source, file in page_files]

    tests: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for uid, node in (manifest.get("nodes") or {}).items():
        if (node.get("resource_type") or uid.split(".", 1)[0]) != "test":
            continue
        attached = node.get("attached_node") or next(
            (n for n in (node.get("depends_on") or {}).get("nodes") or [] if n in by_uid), None
        )
        if attached:
            result = inputs.results.get(uid)
            tests[attached].append(
                {
                    "name": _test_label(node, by_uid),
                    "column": node.get("column_name"),
                    "status": result.get("status") if result else None,
                }
            )
    semantic: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sm in (manifest.get("semantic_models") or {}).values():
        for parent in (sm.get("depends_on") or {}).get("nodes") or []:
            semantic[parent].append(sm)
    measure_models: dict[str, str] = {}
    for parent, sms in semantic.items():
        for sm in sms:
            for measure in sm.get("measures") or []:
                measure_models.setdefault(measure.get("name"), parent)

    def metric_model(node: dict[str, Any]) -> str | None:
        """The model a metric is built on: the one whose semantic model has its measures."""
        return next((measure_models[m] for m in _metric_measures(node) if m in measure_models), None)

    def domain_of(node: dict[str, Any]) -> str:
        return _domain(node, by_uid.get(metric_model(node) or ""), spelled)

    catalog_nodes = {
        **((inputs.catalog or {}).get("nodes") or {}),
        **((inputs.catalog or {}).get("sources") or {}),
    }

    def kind_label(r: Resource) -> str:
        """A model by its layer in a graph or a list of neighbors; anything else by its kind."""
        return r.layer or r.kind

    def ref(r: Resource) -> dict[str, Any]:
        return {"title": r.title, "name": r.name, "label": r.label, "kind": r.kind, "path": r.path}

    def describe(text: str | None, here: str) -> str:
        return content.markdown(text or "", linker.rewriter(None, here)) if text else ""

    def part(item: dict[str, Any], here: str) -> dict[str, Any]:
        """An entity, dimension or measure of a semantic model: just what its table shows."""
        return {
            "name": item.get("name"),
            "label": item.get("label"),
            "type": item.get("type"),
            "agg": item.get("agg"),
            "description_html": describe(item.get("description"), here),
        }

    def lineage(uids: Iterable[str]) -> list[dict[str, Any]]:
        out = []
        for uid in uids:
            if uid in by_uid:
                out.append({**ref(by_uid[uid]), "kind": kind_label(by_uid[uid])})
            elif not uid.startswith(("test.", "unit_test.")):
                out.append(
                    {
                        "title": other_names.get(uid) or uid.split(".")[-1],
                        "kind": uid.split(".", 1)[0].replace("_", " "),
                        "path": None,
                    }
                )
        return sorted(out, key=lambda i: i["title"].lower())

    def in_graph(uid: str) -> bool:
        return uid.split(".", 1)[0] not in ("test", "unit_test", "macro", "operation")

    def graph_parents(uid: str) -> list[str]:
        return [p for p in parent_map.get(uid) or [] if in_graph(p)]

    def graph_children(uid: str) -> list[str]:
        return [c for c in child_map.get(uid) or [] if in_graph(c)]

    def box(uid: str, here: str, column: int, focus: bool = False) -> graph.Box:
        r = by_uid.get(uid)
        if not r:
            name = other_names.get(uid) or uid.split(".")[-1]
            kind = uid.split(".", 1)[0]
            group = kind if kind in GRAPH_GROUPS else "other"
            return graph.Box(uid, name, kind.replace("_", " "), column=column, group=group)
        result = inputs.results.get(uid)
        return graph.Box(
            uid,
            r.title,
            kind_label(r),
            href=content.relative(here, r.path),
            status=status_class(result.get("status")) if result else "none",
            focus=focus,
            column=column,
            group=r.layer or r.kind,
        )

    def drawn(
        boxes: dict[str, graph.Box], edges: set[tuple[str, str]], label: str, **kw: Any
    ) -> dict[str, Any]:
        """A graph, and the layers and kinds in it, for its legend."""
        present = {b.group for b in boxes.values()}
        return {
            "graph_html": str(graph.draw(boxes, edges, label, **kw)),
            "graph_groups": [g for g in GRAPH_GROUPS if g in present],
        }

    def lineage_graph(r: Resource) -> dict[str, Any]:
        columns, edges = graph.neighborhood(r.unique_id, graph_parents, graph_children)
        if len(columns) < 2:
            return {"graph_html": "", "graph_groups": []}
        boxes = {uid: box(uid, r.path, c, uid == r.unique_id) for uid, c in columns.items()}
        return drawn(boxes, edges, f"Lineage of {r.title}", max_rows=graph.MAX_ROWS)

    views: dict[str, dict[str, Any]] = {}

    # The whole project's lineage: what's built, from what.
    built = {r.unique_id for r in all_resources if r.kind in LINEAGE_KINDS}
    if built:
        columns = graph.layers(built, lambda uid: [p for p in graph_parents(uid) if p in built])
        views["lineage/"] = {
            "view": "lineage",
            **drawn(
                {uid: box(uid, "lineage/", c) for uid, c in columns.items()},
                {(p, uid) for uid in built for p in graph_parents(uid) if p in built},
                "Lineage of the project",
            ),
        }

    # One page per resource
    for r in all_resources:
        node = r.node
        here = r.path
        common = {"description_html": describe(node.get("description"), here), "meta": meta_of(node)}
        if r.kind in ("model", "seed", "snapshot", "source"):
            documented = node.get("columns") or {}
            cataloged = ((catalog_nodes.get(r.unique_id) or {}).get("columns")) or {}
            names: list[str] = [
                c.get("name") or key
                for key, c in sorted(cataloged.items(), key=lambda kv: kv[1].get("index") or 0)
            ]
            for key, c in documented.items():
                name = c.get("name") or key
                if name.lower() not in {n.lower() for n in names}:
                    names.append(name)
            doc_by_lower = {(c.get("name") or k).lower(): c for k, c in documented.items()}
            cat_by_lower = {(c.get("name") or k).lower(): c for k, c in cataloged.items()}
            node_tests = tests.get(r.unique_id, [])
            columns_ = [
                {
                    "name": name,
                    "type": (cat_by_lower.get(name.lower()) or {}).get("type")
                    or (doc_by_lower.get(name.lower()) or {}).get("data_type"),
                    "description_html": describe(
                        (doc_by_lower.get(name.lower()) or {}).get("description"), here
                    ),
                    "tests": [t for t in node_tests if (t["column"] or "").lower() == name.lower()],
                    "meta": meta_of(doc_by_lower.get(name.lower()) or {}),
                }
                for name in names
            ]
            metrics = [
                ref(m)
                for m in all_resources
                if m.kind == "metric"
                and (
                    r.unique_id in ((m.node.get("depends_on") or {}).get("nodes") or [])
                    or any(measure_models.get(n) == r.unique_id for n in _metric_measures(m.node))
                )
            ]
            relation = node.get("relation_name") or ".".join(
                p
                for p in (
                    node.get("database"),
                    node.get("schema"),
                    node.get("alias") or node.get("identifier") or node.get("name"),
                )
                if p
            )
            row_count = ((catalog_nodes.get(r.unique_id) or {}).get("stats") or {}).get("row_count") or {}
            views[here] = {
                "view": "node",
                **common,
                "relation": (relation or "").replace('"', ""),
                "materialized": (node.get("config") or {}).get("materialized"),
                "loader": node.get("loader"),
                "tags": node.get("tags") or [],
                "file": node.get("original_file_path"),
                "row_count": row_count.get("value"),
                "columns": columns_,
                "table_tests": [t for t in node_tests if not t["column"]],
                "semantic_models": [
                    {
                        "name": sm.get("name"),
                        "description_html": describe(sm.get("description"), here),
                        "entities": [part(e, here) for e in sm.get("entities") or []],
                        "dimensions": [part(d, here) for d in sm.get("dimensions") or []],
                        "measures": [part(m, here) for m in sm.get("measures") or []],
                    }
                    for sm in semantic.get(r.unique_id, [])
                ],
                "metrics": metrics,
                "parents": lineage(
                    parent_map.get(r.unique_id) or (node.get("depends_on") or {}).get("nodes") or []
                ),
                "children": lineage(child_map.get(r.unique_id) or []),
                **lineage_graph(r),
                "raw_code": (node.get("raw_code") or "").strip(),
                "compiled_code": (node.get("compiled_code") or "").strip(),
            }
        elif r.kind == "metric":
            measures = _metric_measures(node)
            model_uid = metric_model(node)
            dims = []
            if model_uid:
                for sm in semantic.get(model_uid, []):
                    dims += [part(d, here) for d in sm.get("dimensions") or []]
            inputs_ = []
            for name in _metric_inputs(node):
                found = by_uid.get(f"metric.{(node.get('package_name') or '')}.{name}")
                inputs_.append(ref(found) if found else {"title": name, "path": None})
            views[here] = {
                "view": "metric",
                **common,
                "type": node.get("type"),
                "domain": domain_of(node),
                "measures": measures,
                "model": ref(by_uid[model_uid]) if model_uid in by_uid else None,
                "dimensions": dims,
                "inputs": inputs_,
                "filter": _metric_filter(node),
                **lineage_graph(r),
            }
        elif r.kind == "macro":
            views[here] = {
                "view": "macro",
                **common,
                "file": node.get("original_file_path"),
                "arguments": [
                    {
                        "name": a.get("name"),
                        "type": a.get("type"),
                        "description_html": describe(a.get("description"), here),
                    }
                    for a in node.get("arguments") or []
                ],
                "code": (node.get("macro_sql") or "").strip(),
            }

    # Hand-written pages, and the files they refer to
    by_source = {p.source: p for p in pages}
    for page in pages:
        crumbs = []
        if page.path != "pages/" and "index.md" in by_source:
            crumbs.append({"title": by_source["index.md"].title, "path": "pages/"})
        parts = PurePosixPath(page.source).parent.parts
        for depth in range(1, len(parts) + 1):
            folder = "/".join(parts[:depth])
            index = next(
                (by_source[f"{folder}/index{s}"] for s in PAGE_SUFFIXES if f"{folder}/index{s}" in by_source),
                None,
            )
            if index and index is not page:
                crumbs.append({"title": index.title, "path": index.path})
        views[page.path] = {
            "view": "page",
            "title": page.title,
            "source": page.source,
            "body_html": content.without_title(page.html, page.title),
            "description": page.description,
            "summary": page.description or content.plain(content.without_title(page.html, page.title)),
            # A contents list once a page is long enough to need one.
            "contents": page.contents if len(page.contents) >= 3 else [],
            "crumbs": crumbs,
        }
    if pages and "pages/" not in views:
        views["pages/"] = {"view": "page", "title": "Pages", "source": None, "body_html": "", "crumbs": []}
    for source, file in asset_files:
        target = out_dir / "pages" / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, target)

    data = {
        "format": FORMAT,
        "root_package": (manifest.get("metadata") or {}).get("project_name"),
        "git_sha": inputs.git_sha,
        "git_ref": inputs.git_ref,
        "rendered_at": inputs.rendered_at.isoformat() if inputs.rendered_at else None,
        "resources": [
            {
                "kind": r.kind,
                "uid": r.unique_id,
                "name": r.name,
                "label": r.label,
                "title": r.title,
                "path": r.path,
                "group": r.group,
                "folder": _folder(r),
                "folder_title": folder_title(_folder(r), spelled),
                "package": r.package,
                "layer": r.layer,
                "layer_from": r.layer_from,
                "domain": domain_of(r.node) if r.kind == "metric" else None,
                "summary": content.plain(r.node.get("description") or "", 160),
                # Longer, for the cards on the layer and metrics pages, which clamp it to a few lines.
                "description": content.plain(r.node.get("description") or "", 1200),
                "result": _result(inputs.results.get(r.unique_id)),
            }
            for r in all_resources
        ],
        "tree": page_tree(pages, spelled),
        "spelled": spelled,
        "views": views,
    }
    (out_dir / "site.json").write_text(json.dumps(data, separators=(",", ":"), default=str))
    return Built(pages=len(views), broken_links=linker.broken)


def _metric_measures(node: dict[str, Any]) -> list[str]:
    params = node.get("type_params") or {}
    names: list[str] = []
    value = params.get("measure")
    if isinstance(value, dict) and value.get("name"):
        names.append(value["name"])
    elif isinstance(value, str):
        names.append(value)
    for m in params.get("input_measures") or []:
        if isinstance(m, dict) and m.get("name") and m["name"] not in names:
            names.append(m["name"])
    return names


def _metric_inputs(node: dict[str, Any]) -> list[str]:
    params = node.get("type_params") or {}
    out = []
    for m in params.get("metrics") or []:
        name = m.get("name") if isinstance(m, dict) else m
        if isinstance(name, str):
            out.append(name)
    for key in ("numerator", "denominator"):
        value = params.get(key)
        if isinstance(value, dict) and value.get("name") and value["name"] not in out:
            out.append(value["name"])
    return out


def _metric_filter(node: dict[str, Any]) -> str | None:
    f = node.get("filter")
    if isinstance(f, dict):
        where = f.get("where_filters") or []
        texts = [
            w.get("where_sql_template") for w in where if isinstance(w, dict) and w.get("where_sql_template")
        ]
        return " and ".join(texts) or None
    return f if isinstance(f, str) else None
