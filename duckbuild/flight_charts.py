"""A flight run's workflow, as MotherDuck's Flight Explainer shows it: the steps its chart declares, joined to the
@flight-run lines in its log, with each one's progress and time.

The chart is a Mermaid flowchart, always drawn as a vertical list of steps with their links beside it. A flight without
one, or with one that can't be read, gets its steps in the order it logged them.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from duckbuild.db import Conn
from duckbuild.flights import FIELD, FINISHED, PROGRESS, events

# Reading the chart


@dataclass
class Node:
    id: str
    label: str
    decision: bool = False
    classes: set[str] = field(default_factory=set)


@dataclass
class Chart:
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: list[tuple[str, str, str]] = field(default_factory=list)  # from, to, label

    @property
    def branches(self) -> bool:
        return any(label for _, _, label in self.edges) or any(n.decision for n in self.nodes.values())


# An id's hyphens are always inside it, so a-->b is a link.
ID = re.compile(r"\w+(?:-\w+)*")
END = r"(?:--+(?:>|-|[xo](?=\s))|==+(?:>|=)|-\.+-(?:>|[xo](?=\s))?|~~~+)"
LINK = re.compile(rf"\s*(?:\w+@)?<?{END}\s*")
LABELLED_LINK = re.compile(rf"\s*<?(?:--|==|-\.)\s*(?P<text>[^\s>-].*?)\s*(?:{END}|\.+-+>?)\s*")
CLOSING = {"[": "]", "(": ")", "{": "}", ">": "]"}
SKIPPED = ("flowchart", "graph", "end", "subgraph", "direction", "classDef", "style", "linkStyle", "click")


def parse(text: str | None) -> Chart | None:
    """The flowchart's steps and links, or None when there's no chart or it can't be read for certain."""
    chart = Chart()
    try:
        for statement in _statements(text or ""):
            word = statement.split()[0]
            if word == "class":
                parts = statement.split()
                for name in "".join(parts[1:-1]).split(","):
                    if name in chart.nodes:
                        chart.nodes[name].classes.add(parts[-1])
            elif word not in SKIPPED:
                _chain(chart, statement)
    except ValueError:
        return None
    return chart if chart.nodes else None


def _statements(text: str) -> list[str]:
    """The text cut at line ends and semicolons, without comments, leaving quoted labels whole. Class statements come
    last, since they may name steps declared further down."""
    out: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("%%"):
            continue
        parts = re.findall(r'(?:"[^"]*"|[^";])+', re.sub(r"\s%%.*$", "", line))
        out += [p.strip() for p in parts if p.strip()]
    return sorted(out, key=lambda s: s.startswith("class "))


def _chain(chart: Chart, text: str) -> None:
    before, at = _group(chart, text, 0)
    while text[at:].strip():
        label = ""
        if match := LINK.match(text, at):
            at = match.end()
            if text.startswith("|", at):
                end = text.index("|", at + 1)
                label, at = text[at + 1 : end].strip().strip('"'), end + 1
        elif match := LABELLED_LINK.match(text, at):
            label, at = match["text"].strip('"'), match.end()
        else:
            raise ValueError(text)
        after, at = _group(chart, text, at)
        chart.edges += [(a, b, label) for a in before for b in after]
        before = after


def _group(chart: Chart, text: str, at: int) -> tuple[list[str], int]:
    """One end of a link: a step, or several joined by &."""
    names: list[str] = []
    while True:
        at += len(text[at:]) - len(text[at:].lstrip())
        match = ID.match(text, at)
        if not match:
            raise ValueError(text)
        at = match.end()
        node = chart.nodes.setdefault(match[0], Node(match[0], match[0]))
        names.append(node.id)
        if text.startswith("@{", at):
            end = text.index("}", at)
            if label := re.search(r'label:\s*"([^"]*)"', text[at:end]):
                node.label = label[1]
            at = end + 1
        elif text[at : at + 1] in CLOSING:
            end = _closing(text, at)
            node.decision = text[at] == "{" and text[at + 1] != "{"
            label = re.sub(r"<br\s*/?>", " ", text[at + 1 : end]).strip("[](){}/\\ ")
            node.label = label.strip('"').strip() or node.id
            at = end + 1
        while match := re.compile(r":::([\w-]+)").match(text, at):
            node.classes.add(match[1])
            at = match.end()
        if not (match := re.compile(r"\s*&\s*").match(text, at)):
            return names, at
        at = match.end()


def _closing(text: str, at: int) -> int:
    """Where the shape opened at `at` closes, past nested brackets and quoted text."""
    opening, closing = text[at], CLOSING[text[at]]
    depth, quoted = 0, False
    for i in range(at, len(text)):
        if text[i] == '"':
            quoted = not quoted
        elif not quoted and text[i] == opening:
            depth += 1
        elif not quoted and text[i] == closing:
            depth -= 1
            if depth == 0 or opening == ">":
                return i
    raise ValueError(text)


# Reading the log


def steps(log: str | None) -> dict[str, dict[str, Any]]:
    """Each step a log's @flight-run lines report, in the order they first appeared, with its instances by key (most
    steps have one, "_") and the branches it took. The run's own @flight line isn't a step."""
    out: dict[str, dict[str, Any]] = {}
    for line in events(log):
        match = PROGRESS.match(line)
        if not match or match[1] == "@flight":
            continue
        node, status, rest = match.groups()
        said: dict[str, list[str]] = {}
        for f in FIELD.finditer(rest):
            said.setdefault(f[1], []).append(next(g for g in f.groups()[1:] if g is not None))
        step = out.setdefault(node, {"instances": {}, "branches": set()})
        step["branches"].update(said.get("branch", []))
        key = said.get("key", ["_"])[-1]
        one = step["instances"].setdefault(key, {"key": key, "effects": [], "started": None, "ended": None})
        one["status"] = status
        for name in ("rows", "error", "done", "total", "progress", "flight", "run"):
            if name in said:
                one[name] = said[name][-1]
        for effect in ",".join(said.get("effect", [])).split(","):
            if effect.strip() and effect.strip() not in one["effects"]:
                one["effects"].append(effect.strip())
        if moment := _moment(said.get("ts", [""])[-1]):
            if status == "running":
                one["started"] = one["started"] or moment
            else:
                one["ended"] = moment
    return out


def _moment(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _rollup(statuses: list[str]) -> str:
    for status in ("running", "failed", "stalled"):
        if status in statuses:
            return status
    return "skipped" if all(s == "skipped" for s in statuses) else "ok"


# What the page shows

STATUS_WORDS = {
    "waiting": "Not started",
    "running": "Running",
    "ok": "Finished",
    "failed": "Failed",
    "stalled": "Didn't finish",
    "skipped": "Skipped",
}
EFFECTS = {"table": ("fa-table", "tables"), "net": ("fa-globe", "endpoints"), "file": ("fa-file", "files")}
# The lane graph, in pixels: a row's height, the space between lanes, a step's mark and how many lanes fit.
ROW, LANE, MARK, MOST_LANES = 36, 24, 5, 8


def view(
    chart_text: str | None,
    log: str | None,
    *,
    finished: bool,
    truncated: bool = False,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """The workflow as its template draws it, or None when the flight has no chart and logged no steps."""
    chart, logged = parse(chart_text) or Chart(), steps(log)
    for name in logged:
        chart.nodes.setdefault(name, Node(name, name))
    if not chart.nodes:
        return None
    now = now or datetime.now(UTC)
    rows: dict[str, dict[str, Any]] = {}
    for name in _order(chart):
        node, step = chart.nodes[name], logged.get(name)
        instances = list(step["instances"].values()) if step else []
        for one in instances:
            if one["status"] == "running" and finished:
                one["status"] = "stalled"
        if instances:
            status = _rollup([i["status"] for i in instances])
        else:
            # A log that lost its start may have lost this step's lines too.
            status = "skipped" if finished and not truncated else "waiting"
        keyed = [i for i in instances if i["key"] != "_"]
        rows[name] = {
            "id": name,
            "label": node.label,
            "decision": node.decision,
            "status": status,
            "words": STATUS_WORDS[status],
            "effects": _effects([e for i in instances for e in i["effects"]], instances),
            "progress": _progress(node, instances),
            **_span(instances, now),
            "errors": [i["error"] for i in instances if i.get("error") and i["key"] == "_"],
            "instances": [
                {
                    "key": i["key"],
                    "status": i["status"],
                    "words": STATUS_WORDS[i["status"]],
                    "effects": _effects(i["effects"], [i]),
                    "progress": _progress(None, [i]),
                    "error": i.get("error"),
                    **_span([i], now),
                }
                for i in keyed
            ],
        }
    out = list(rows.values())
    ticks = _timeline([*out, *(i for r in out for i in r["instances"])])
    return {"rows": out, "ticks": ticks, "height": ROW, "width": _rail(chart, rows, logged, finished)}


def for_run(conn: Conn, table: str, run: dict[str, Any], flight_id: Any) -> dict[str, Any] | None:
    """The run's workflow for its page. While the run is going, this also says someone is watching, so the worker keeps
    reading its log."""
    finished = run["status"] in FINISHED
    if not finished:
        conn.execute(f"update {table} set watched_at = now() where id = %s", (run["id"],))
    chart = conn.execute(
        "select chart from flight_charts where flight_id = %s and version = %s",
        (flight_id, run["flight_version"]),
    ).fetchone()
    return view(
        chart["chart"] if chart else None, run["log"], finished=finished, truncated=run["log_truncated"]
    )


def _order(chart: Chart) -> list[str]:
    """Each step after those that lead to it, otherwise as declared. A loop's steps stay as declared."""
    left = list(chart.nodes)
    out: list[str] = []
    while left:
        waiting = {b for a, b, _ in chart.edges if a in left and a != b}
        out.append(next((n for n in left if n not in waiting), left[0]))
        left.remove(out[-1])
    return out


def _effects(effects: list[str], instances: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What a step touched: by name when it's one thing of its kind, else how many."""
    out = []
    by_kind: dict[str, list[str]] = {}
    for effect in dict.fromkeys(effects):
        kind, _, detail = effect.partition(":")
        by_kind.setdefault(kind if detail else "other", []).append(detail or effect)
    for kind, names in by_kind.items():
        icon, plural = EFFECTS.get(kind, ("fa-circle-nodes", "others"))
        text = names[0] if len(names) == 1 else f"{len(names)} {plural}"
        out.append({"icon": icon, "text": text, "title": ", ".join(names[:30])})
    for child in dict.fromkeys((i["flight"], i.get("run")) for i in instances if i.get("flight")):
        text = f"{child[0]} #{child[1]}" if child[1] else child[0]
        out.append({"icon": "fa-plane", "text": text, "title": text})
    return out


def _progress(node: Node | None, instances: list[dict[str, Any]]) -> str:
    classes = node.classes if node else set()
    if "fanout" in classes or len(instances) > 1:
        settled = sum(i["status"] in ("ok", "failed", "skipped") for i in instances)
        return f"{settled:,} / {len(instances):,}" if instances else "—"
    one = instances[0] if instances else {}
    done, total, share = _number(one.get("done")), _number(one.get("total")), _number(one.get("progress"))
    if share is None and done is not None and total:
        share = done / total
    if done is not None and total and "percent" not in classes:
        return f"{done:,.0f} / {total:,.0f}"
    if share is not None:
        return f"{share:.0%}"
    rows = _number(one.get("rows"))
    return f"{rows:,.0f} row{'s' if rows != 1 else ''}" if rows is not None else "—"


def _number(value: str | None) -> float | None:
    return float(value) if value and re.fullmatch(r"\d+(\.\d+)?", value) else None


def _span(instances: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """When a step started and ended, from its instances' ts= fields. One still running ends now."""
    started = [i["started"] for i in instances if i["started"]]
    ended = [
        i["ended"] or (now if i["status"] == "running" else None)
        for i in instances
        if i["started"] and (i["ended"] or i["status"] == "running")
    ]
    if not started or not ended:
        return {"started": None, "ended": None, "took": None, "bar": None}
    start, end = min(started), max(*ended, min(started))
    return {"started": start, "ended": end, "took": took((end - start).total_seconds()), "bar": None}


def took(seconds: float) -> str:
    if seconds < 1:
        return f"{round(seconds * 1000)}ms"
    if seconds < 59.95:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {rest}s"


STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 43200, 86400)


def _timeline(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Place each span's bar on one timeline, in percent, and return its ticks."""
    timed = [s for s in spans if s["started"]]
    if not timed:
        return []
    start = min(s["started"] for s in timed)
    length = max((max(s["ended"] for s in timed) - start).total_seconds(), 0.1)
    for s in timed:
        s["bar"] = {
            "left": round((s["started"] - start).total_seconds() / length * 100, 2),
            "width": round((s["ended"] - s["started"]).total_seconds() / length * 100, 2),
        }
    step = next((s for s in STEPS if length / s <= 4), length / 4)
    ticks = []
    at = 0.0
    while at <= length * 0.95:
        label = f"{at:g}s" if step < 60 else f"{at / 60:g}m" if step < 3600 else f"{at / 3600:g}h"
        ticks.append({"left": round(at / length * 100, 2), "label": label})
        at += step
    return ticks


def _rail(
    chart: Chart, rows: dict[str, dict[str, Any]], logged: dict[str, dict[str, Any]], finished: bool
) -> int:
    """Give each row its mark's place and the links drawn beside it, as SVG paths. Returns the graph's width.

    A step takes over the lane of the one before it when it's the last that step leads to; otherwise it gets a lane to
    the left. A link runs down the lane it starts in, then turns into the step it leads to."""
    place = {name: i for i, name in enumerate(rows)}
    # A link back up, such as a retry's, isn't drawn.
    edges = [e for e in dict.fromkeys(chart.edges) if place[e[0]] < place[e[1]]]
    until: list[int] = []  # The row each lane is in use to.
    lane: dict[str, int] = {}
    for name, at in place.items():
        ending = [lane[a] for a, b, _ in edges if b == name and until[lane[a]] == at]
        free = [i for i, last in enumerate(until) if last < at]
        lane[name] = min(ending or free or [len(until)])
        if lane[name] == len(until):
            until.append(at)
        until[lane[name]] = max([place[b] for a, b, _ in edges if a == name], default=at)
    if len(until) > MOST_LANES:
        edges, lane, until = [], dict.fromkeys(lane, 0), [0]

    def x(name: str) -> int:
        return LANE // 2 + (len(until) - 1 - lane[name]) * LANE

    for name, row in rows.items():
        row |= {"x": x(name), "links": [], "below": []}
    ordered, middle, gap = list(rows.values()), ROW // 2, MARK + 2
    # Links taken are drawn last, over those that share a lane with them.
    states = [(_state(e, rows, logged, finished), e) for e in edges]
    for state, (a, b, _) in sorted(states, key=lambda s: s[0] == "taken"):
        left, right = x(a), x(b)
        for at in range(place[a], place[b]):
            ordered[at]["links"].append(
                {
                    "state": state,
                    "path": f"M{left} {middle + gap if at == place[a] else 0}V{ROW}",
                    "arrow": None,
                }
            )
            ordered[at]["below"].append({"state": state, "x": left})
        if left == right:
            tip = middle - gap
            path, arrow = f"M{left} 0V{tip - 4}", f"M{left - 4} {tip - 5}h8l-4 5z"
        else:
            way = 1 if right > left else -1
            tip = right - way * gap
            path = f"M{left} 0V{middle - 6}q0 6 {way * 6} 6H{tip - way * 4}"
            arrow = f"M{tip - way * 5} {middle - 4}v8l{way * 5} -4z"
        ordered[place[b]]["links"].append({"state": state, "path": path, "arrow": arrow})
    return len(until) * LANE


def _state(
    edge: tuple[str, str, str],
    rows: dict[str, dict[str, Any]],
    logged: dict[str, dict[str, Any]],
    finished: bool,
) -> str:
    """Whether the run went down a link: taken, untaken (the step said it went another way) or idle (not that's known).
    Without a branch= to say, it's taken once the steps at both ends have run."""
    a, b, label = edge
    said = logged[a]["branches"] if a in logged else set()
    if label and said:
        return "taken" if label in said else "untaken"
    ran = ("ok", "failed", "stalled") if finished else ("ok", "failed")
    return "taken" if rows[a]["status"] in ran and rows[b]["status"] in ran else "idle"
