"""Reading a built site: the web app's side of build.py.

A build directory never changes once docs_sites points at it, so each one is read once and kept in memory, a few
at a time. Prose and graphs were sanitized when the site was built, so fields named `*_html` come back as Markup.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any

from markupsafe import Markup

from duckbuild.docs.build import FORMAT, LAYERS, status_class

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
    "intermediate": "fa-solid fa-cubes",
    "staging": "fa-solid fa-cube",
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
# Each layer's page.
LAYER_PATHS = {"mart": "marts/", "intermediate": "intermediate/", "staging": "staging/"}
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
        """Whether the site has a page at `path`: a resource's, a hand-written one, or a list."""
        return path in self.views or path in self.lists()

    def lists(self) -> list[str]:
        """The site's list pages that have anything to list: the overview, a page per layer, metrics, and the rest."""
        paths = [""] + [LAYER_PATHS[layer] for layer in LAYERS if self.of_layer(layer)]
        return paths + [
            f"{kind}s/" for kind in ("metric", "source", "seed", "snapshot", "macro") if self.of_kind(kind)
        ]

    @cached_property
    def nav(self) -> dict[str, Any]:
        """What the docs sidebar lists, below the hand-written pages: marts down to each one, metrics by domain,
        intermediate and staging by folder, then the other kinds with how many there are."""
        groups = []
        for layer in LAYERS:
            rows = self.of_layer(layer)
            if rows:
                groups.append(
                    {
                        "title": TITLES[layer],
                        "path": LAYER_PATHS[layer],
                        "glyph": GLYPHS[layer],
                        "count": len(rows),
                        "open": layer == "mart",
                    }
                    | folders(rows, "folder")
                )
            metrics = self.of_kind("metric")
            if layer == "mart" and metrics:
                groups.append(
                    {
                        "title": TITLES["metric"],
                        "path": "metrics/",
                        "glyph": GLYPHS["metric"],
                        "count": len(metrics),
                        # A project can have hundreds: they're listed by domain, each linking to its heading.
                        "open": False,
                    }
                    | folders(metrics, "domain", last="Other")
                )
        more = [
            (f"{k}s/", TITLES[k], len(self.of_kind(k)), GLYPHS[k])
            for k in ("source", "seed", "snapshot", "macro")
        ]
        # A group of just one folder doesn't need it: its models or metrics are listed under the group itself, and a
        # folder that only links to its heading is left out. Intermediate and staging list only their folders, never
        # their models, even those in no folder; so do metrics, by domain.
        for g in groups:
            if len(g["folders"]) == 1 and not g["loose"]:
                g["loose"] = g["folders"][0]["rows"]
                g["folders"] = []
            if not g["open"]:
                g["loose"] = []
        return {"groups": groups, "more": [m for m in more if m[2]]}


def folder_title(folder: str) -> str:
    """A folder's name as a heading: finance/job_cost is Finance / Job Cost. A name with capitals is kept as it is."""
    return " / ".join(
        part if part != part.lower() else " ".join(w.capitalize() for w in re.split(r"[_\-\s]+", part) if w)
        for part in folder.split("/")
    )


def folder_id(folder: str) -> str:
    """A folder's anchor on its layer's page."""
    return "folder-" + (re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-") or "other")


def folders(rows: list[dict[str, Any]], key: str, last: str | None = None) -> dict[str, Any]:
    """Resources by folder (or domain), each folder with its title, anchor and resources, sorted by title; those
    in no folder are `loose`, listed before the folders."""
    by: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(rows, key=lambda r: r["title"].lower()):
        by.setdefault(r[key] or "", []).append(r)
    names = sorted((n for n in by if n), key=lambda n: (n == last, folder_title(n).lower()))
    return {
        "loose": by.get("", []),
        "folders": [
            {"name": n, "title": folder_title(n) if key == "folder" else n, "id": folder_id(n), "rows": by[n]}
            for n in names
        ],
    }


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
