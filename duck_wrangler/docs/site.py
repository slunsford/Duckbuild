"""Reading a built site: the web app's side of build.py.

A build directory never changes once docs_sites points at it, so each one is read once and kept in memory, a few
at a time. Prose and graphs were sanitized when the site was built, so fields named `*_html` come back as Markup.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from markupsafe import Markup

from duck_wrangler.docs.build import FORMAT, LAYERS, status_class

CACHED_SITES = 8
TITLES = {
    "mart": "Marts",
    "intermediate": "Intermediate",
    "staging": "Staging",
    "model": "Models",
    "metric": "Metrics",
    "source": "Sources",
    "seed": "Seeds",
    "snapshot": "Snapshots",
    "macro": "Macros",
}
# Each kind of page's icon, in the tabs and the jump menu.
GLYPHS = {
    "mart": "fa-solid fa-table",
    "model": "fa-solid fa-cube",
    "metric": "fa-solid fa-chart-line",
    "source": "fa-solid fa-database",
    "seed": "fa-solid fa-seedling",
    "snapshot": "fa-solid fa-camera",
    "macro": "fa-solid fa-code",
    "page": "fa-regular fa-file-lines",
    "overview": "fa-solid fa-house",
    "lineage": "fa-solid fa-diagram-project",
}
LAYER_FROM = {
    "meta": "set in its meta",
    "folder": "from its folder",
    "name": "from its name",
    "lineage": "from its lineage",
}


@dataclass
class Site:
    data: dict[str, Any]
    resources: list[dict[str, Any]]
    views: dict[str, dict[str, Any]]
    by_path: dict[str, dict[str, Any]]

    @property
    def rendered_at(self) -> datetime | None:
        return self.data.get("rendered_at")

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.resources if r["kind"] == kind]

    def of_layer(self, layer: str) -> list[dict[str, Any]]:
        return [r for r in self.resources if r["kind"] == "model" and r["layer"] == layer]

    def has(self, path: str) -> bool:
        """Whether the site has a page at `path`: a resource's, a hand-written one, or a tab."""
        return path in self.views or path in {t[0] for t in self.tabs()}

    def tabs(self) -> list[tuple[str, str, str, int | None]]:
        """The site's tabs (path, label, icon, and how many it lists), marts and metrics first; empty ones are left
        out."""
        marts = len(self.of_layer("mart"))
        counts = {kind: len(self.of_kind(kind)) for kind in TITLES}
        tabs: list[tuple[str, str, str, int | None]] = [("", "Overview", GLYPHS["overview"], None)]
        tabs += [("marts/", "Marts", GLYPHS["mart"], marts)] if marts else []
        for kind in ("metric", "model", "source", "seed", "snapshot", "macro"):
            if counts[kind]:
                tabs.append((f"{kind}s/", TITLES[kind], GLYPHS[kind], counts[kind]))
        if "lineage/" in self.views:
            tabs.append(("lineage/", "Lineage", GLYPHS["lineage"], None))
        if "pages/" in self.views:
            tabs.append(("pages/", "Pages", GLYPHS["page"], None))
        return tabs


def breakable(text: str) -> Markup:
    """A dbt name that may wrap after its underscores, not in the middle of a word."""
    return Markup("_<wbr>").join(str(text).split("_"))


def _revive(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {k: _revive(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_revive(v) for v in value]
    if isinstance(value, str):
        if key.endswith("_html"):
            return Markup(value)
        if key.endswith("_at"):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None
    return value


@lru_cache(maxsize=CACHED_SITES)
def load(build_dir: Path) -> Site | None:
    """The site in a build directory, or None when there's none (or it's from an older version of this code)."""
    try:
        data = _revive(json.loads((build_dir / "site.json").read_text()))
    except OSError, ValueError:
        return None
    if data.get("format") != FORMAT:
        return None
    for r in data["resources"]:
        r["status"] = status_class(r["result"]["status"]) if r["result"] else None
    return Site(data, data["resources"], data["views"], {r["path"]: r for r in data["resources"]})


def layer_rank(r: dict[str, Any]) -> int:
    """Marts and metrics first, then the models below them, then everything else."""
    if r["kind"] == "metric":
        return 1
    if r["kind"] == "model":
        return 0 if r["layer"] == "mart" else 2 + (LAYERS.index(r["layer"]) if r["layer"] in LAYERS else 3)
    return 6
