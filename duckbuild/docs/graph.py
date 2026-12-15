"""Lineage graphs, drawn as SVG when the site is rendered, so a page shows its graph with no script and no wait.

Upstream is on the left and downstream on the right. Each node sits in a column one past the furthest node
that feeds it, so every edge points right, and the nodes in a column are ordered to keep edges from crossing
where that's cheap to work out (the barycenter method, a few sweeps each way).
"""

import math
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from html import escape

from markupsafe import Markup

# A column is as wide as its longest name needs, between the narrowest box and the most of a name that shows.
MIN_WIDTH = 184
MAX_TITLE_WIDTH = 270
# About how wide each character of a name is drawn, measured in the system font at the size names are.
CHAR_WIDTHS = {
    char: width
    for width, chars in {
        3.2: " |ijlI",
        3.9: "!',./:;",
        4.8: "frt()[]{}",
        5.9: "*-1",
        6.8: "Jksvxyz",
        7.1: "FLace7",
        7.5: "E_hnou",
        7.8: "bdgpq25",
        9.4: "CDGHNOQU",
        10.2: "w…",
        11.4: "mM@%",
        12.4: "W",
    }.items()
    for char in chars
}
OTHER_CHAR_WIDTH = 8.3
HEIGHT = 44
# A box's corners (the stylesheet's --radius), and the status capsule inside its left edge: set in by BAR_INSET, its
# outer corners round with the box's, less the inset, so the two curves run side by side; its inner ones round a little.
RADIUS = 12
BAR_INSET = 4
BAR_WIDTH = 6
BAR_INNER = 2
TEXT_LEFT = BAR_INSET + BAR_WIDTH + 8


def _bar_corner() -> tuple[float, float]:
    """Where, from the capsule's top left, its outer curve meets its inner corner's: where the circles cross."""
    outer = RADIUS - BAR_INSET
    (ax, ay, ar), (bx, by, br) = (outer, outer, outer), (BAR_WIDTH - BAR_INNER, BAR_INNER, BAR_INNER)
    d = math.hypot(bx - ax, by - ay)
    a = (ar**2 - br**2 + d**2) / (2 * d)
    h = math.sqrt(ar**2 - a**2)
    mx, my = ax + a * (bx - ax) / d, ay + a * (by - ay) / d
    return round(mx + h * (ay - by) / d, 2), round(my + h * (bx - ax) / d, 2)


BAR_CORNER = _bar_corner()


def _bar(x: float, y: float) -> str:
    """The status capsule's outline for the box at x, y."""
    left, top, bottom, outer = x + BAR_INSET, y + BAR_INSET, y + HEIGHT - BAR_INSET, RADIUS - BAR_INSET
    right, (cx, cy) = left + BAR_WIDTH, BAR_CORNER
    return (
        f"M{left:g} {top + outer:g}A{outer} {outer} 0 0 1 {left + cx:g} {top + cy:g}"
        f"A{BAR_INNER} {BAR_INNER} 0 0 1 {right:g} {top + BAR_INNER:g}V{bottom - BAR_INNER:g}"
        f"A{BAR_INNER} {BAR_INNER} 0 0 1 {left + cx:g} {bottom - cy:g}"
        f"A{outer} {outer} 0 0 1 {left:g} {bottom - outer:g}Z"
    )

COLUMN_GAP = 48
ROW_GAP = 12
PAD = 2
# A resource's own graph shows this many steps each way (more columns, when a longer path joins them), and at most this many nodes in a column; the rest of a
# column folds into one "N more" box. The lists below the graph name every neighbor.
DEPTH = 2
MAX_ROWS = 12
SWEEPS = 4
# A graph a little wider than its panel shrinks to fit, down to this scale; a wider one scrolls instead.
MIN_SCALE = 0.75


@dataclass
class Box:
    key: str
    title: str
    kind: str
    href: str | None = None
    status: str = "none"
    focus: bool = False
    column: int = 0
    # What it's colored by when a graph is colored by layer: a model's layer, or another resource's kind.
    group: str = ""


def neighborhood(
    focus: str,
    parents: Callable[[str], Iterable[str]],
    children: Callable[[str], Iterable[str]],
    depth: int = DEPTH,
) -> tuple[dict[str, int], set[tuple[str, str]]]:
    """The nodes within `depth` steps up or down from `focus`, with each one's column (0 is the focus), and the
    edges between them that run with the flow: into the focus from upstream, out of it downstream."""
    up = _reach(focus, parents, depth)
    down = _reach(focus, children, depth)
    up.discard(focus)
    down.discard(focus)
    down -= up  # A cycle can't happen in dbt, but a broken manifest shouldn't loop or double a node.

    columns = {focus: 0}

    def above(key: str) -> int:
        # How far left: one past the furthest of its children that are also in the upstream half.
        if key not in columns:
            columns[key] = 0  # Guards a cycle.
            columns[key] = min([above(c) - 1 for c in children(key) if c in up or c == focus] or [-1])
        return columns[key]

    def below(key: str) -> int:
        if key not in columns:
            columns[key] = 0
            columns[key] = max([below(p) + 1 for p in parents(key) if p in down or p == focus] or [1])
        return columns[key]

    for key in sorted(up):
        above(key)
    for key in sorted(down):
        below(key)
    edges = {
        (p, key)
        for key in columns
        for p in parents(key)
        if p in columns and columns[p] < columns[key] and not (p in down and key in up)
    }
    return columns, edges


def _reach(start: str, step: Callable[[str], Iterable[str]], depth: int) -> set[str]:
    seen = {start}
    frontier = [start]
    for _ in range(depth):
        frontier = [n for key in frontier for n in step(key) if n not in seen]
        seen.update(frontier)
        if not frontier:
            break
    return seen


def layers(keys: Iterable[str], parents: Callable[[str], Iterable[str]]) -> dict[str, int]:
    """Columns for a whole graph: a node is one past its furthest parent, and a node nothing feeds (a source, a
    seed) sits just left of the first thing it feeds rather than out at the far left."""
    keys = set(keys)
    columns: dict[str, int] = {}
    children: dict[str, list[str]] = defaultdict(list)
    for key in keys:
        for p in parents(key):
            if p in keys:
                children[p].append(key)
    order = _topological(keys, lambda k: [p for p in parents(k) if p in keys])
    for key in order:
        columns[key] = max([columns[p] + 1 for p in parents(key) if p in columns] or [0])
    for key in reversed(order):
        if not [p for p in parents(key) if p in keys] and children[key]:
            columns[key] = min(columns[c] for c in children[key]) - 1
    return columns


def _topological(keys: set[str], parents: Callable[[str], list[str]]) -> list[str]:
    remaining = {k: len(set(parents(k))) for k in keys}
    children: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        for p in set(parents(k)):
            children[p].append(k)
    ready = sorted(k for k, n in remaining.items() if n == 0)
    out: list[str] = []
    while ready:
        key = ready.pop()
        out.append(key)
        for c in children[key]:
            remaining[c] -= 1
            if remaining[c] == 0:
                ready.append(c)
    # Whatever's left is in a cycle; it goes last, in name order, rather than not at all.
    return out + sorted(k for k in keys if k not in set(out))


def _text_width(text: str) -> float:
    return sum(CHAR_WIDTHS.get(char, OTHER_CHAR_WIDTH) for char in text)


def _shown(title: str) -> str:
    """A name, cut short if it's wider than a box can be."""
    if _text_width(title) <= MAX_TITLE_WIDTH:
        return title
    while _text_width(title + "…") > MAX_TITLE_WIDTH:
        title = title[:-1]
    return title + "…"


def draw(
    boxes: dict[str, Box], edges: set[tuple[str, str]], label: str, max_rows: int | None = None
) -> Markup:
    """The graph as an inline SVG. `boxes` carry their columns; edges run from a lower column to a higher."""
    if not boxes:
        return Markup("")
    first = min(b.column for b in boxes.values())
    by_column: dict[int, list[str]] = defaultdict(list)
    for key, box in boxes.items():
        box.column -= first
        by_column[box.column].append(key)
    count = max(by_column) + 1
    for keys in by_column.values():
        keys.sort(key=lambda k: (boxes[k].title.lower(), k))
    ins: dict[str, list[str]] = defaultdict(list)
    outs: dict[str, list[str]] = defaultdict(list)
    for a, b in edges:
        outs[a].append(b)
        ins[b].append(a)

    def reorder(column: int, neighbors: dict[str, list[str]]) -> None:
        keys = by_column.get(column)
        if not keys:
            return
        here = {k: i for i, k in enumerate(keys)}
        rank = {k: i for c in by_column.values() for i, k in enumerate(c)}

        def center(key: str) -> float:
            near = [rank[n] for n in neighbors[key] if n in rank]
            return sum(near) / len(near) if near else here[key]

        keys.sort(key=lambda k: (center(k), here[k]))

    for _ in range(SWEEPS):
        for column in range(1, count):
            reorder(column, ins)
        for column in range(count - 2, -1, -1):
            reorder(column, outs)

    # A crowded column keeps its first nodes in that order and folds the rest into one box.
    if max_rows:
        for column, keys in by_column.items():
            if len(keys) <= max_rows:
                continue
            kept, folded = keys[: max_rows - 1], keys[max_rows - 1 :]
            more = f"more:{column}"
            boxes[more] = Box(more, f"{len(folded)} more", "", column=column)
            for key in folded:
                del boxes[key]
            gone = set(folded)
            edges = {(more if a in gone else a, more if b in gone else b) for a, b in edges}
            edges = {(a, b) for a, b in edges if a != b}
            by_column[column] = [*kept, more]

    tallest = max(len(keys) for keys in by_column.values())
    widths = {
        column: max(MIN_WIDTH, *(round(TEXT_LEFT + 8 + _text_width(_shown(boxes[k].title))) for k in keys))
        for column, keys in by_column.items()
    }
    lefts: dict[int, int] = {}
    left = PAD
    for column in range(count):
        lefts[column] = left
        left += widths.get(column, MIN_WIDTH) + COLUMN_GAP
    width = left - COLUMN_GAP + PAD
    height = tallest * HEIGHT + (tallest - 1) * ROW_GAP + 2 * PAD
    place: dict[str, tuple[float, float]] = {}
    for column, keys in by_column.items():
        top = PAD + (height - 2 * PAD - (len(keys) * HEIGHT + (len(keys) - 1) * ROW_GAP)) / 2
        for i, key in enumerate(keys):
            place[key] = (lefts[column], top + i * (HEIGHT + ROW_GAP))

    ids = {key: f"n{i}" for i, key in enumerate(boxes)}
    focus = next((k for k, b in boxes.items() if b.focus), None)
    parts = [
        f'<svg class="docs-graph-svg" width="{width:g}" height="{height:g}" viewBox="0 0 {width:g} {height:g}"'
        f' style="width: min({width:g}px, max(100%, {width * MIN_SCALE:g}px))"'
        f' role="group" aria-label="{escape(label)}">'
    ]
    for a, b in sorted(edges, key=lambda e: (e[0] == focus or e[1] == focus, e)):
        if a not in place or b not in place:
            continue
        x1, y1 = place[a][0] + widths[boxes[a].column], place[a][1] + HEIGHT / 2
        x2, y2 = place[b][0], place[b][1] + HEIGHT / 2
        bend = COLUMN_GAP * 0.6
        near = " is-near" if focus in (a, b) else ""
        parts.append(
            f'<path class="graph-edge{near}" data-from="{ids[a]}" data-to="{ids[b]}"'
            f' d="M{x1:g} {y1:g}C{x1 + bend:g} {y1:g} {x2 - bend:g} {y2:g} {x2:g} {y2:g}"/>'
        )
    for key, box in boxes.items():
        x, y = place[key]
        title = _shown(box.title)
        classes = (
            "graph-node"
            + (f" layer-{box.group}" if box.group else "")
            + (" is-focus" if box.focus else "")
            + (" is-more" if key.startswith("more:") else "")
        )
        node = [
            f'<rect class="graph-box" x="{x:g}" y="{y:g}" width="{widths[box.column]}" height="{HEIGHT}" rx="{RADIUS}"/>',
            f'<path class="graph-status status-{box.status}" d="{_bar(x, y)}"/>' if box.kind
            else "",
            f'<text class="graph-title" x="{x + TEXT_LEFT:g}" y="{y + (19 if box.kind else 27):g}">{escape(title)}</text>',
            f'<text class="graph-kind" x="{x + TEXT_LEFT:g}" y="{y + 34:g}">{escape(box.kind)}</text>'
            if box.kind
            else "",
            f"<title>{escape(box.title)}{f' ({box.kind})' if box.kind else ''}</title>",
        ]
        inner = "".join(node)
        if box.href is not None and not box.focus:
            parts.append(f'<a class="{classes}" data-node="{ids[key]}" href="{escape(box.href)}">{inner}</a>')
        else:
            current = ' aria-current="page"' if box.focus else ""
            parts.append(f'<g class="{classes}" data-node="{ids[key]}"{current}>{inner}</g>')
    parts.append("</svg>")
    focus_x = place[focus][0] + widths[boxes[focus].column] / 2 if focus else None
    attr = f' data-focus-x="{focus_x:g}"' if focus_x is not None else ""
    return Markup(f'<div class="docs-graph"{attr}>{"".join(parts)}</div>')
