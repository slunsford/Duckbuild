"""A run's node results, grouped for the run page: by outcome, then by resource type.

What needs a look comes first (failures, warnings). Every outcome starts closed, as
a count with its types, until someone opens it. Inside one, the bulk of passing
tests stays closed too, unless the run is small or it needs a look.
"""

import re
from dataclasses import dataclass
from typing import Any

# (key, label, icon, the statuses dbt reports for it). Anything else lands in "other".
BUCKETS = (
    ("failed", "Failed", "fa-solid fa-circle-xmark", {"error", "fail", "runtime error"}),
    ("warned", "Warnings", "fa-solid fa-triangle-exclamation", {"warn"}),
    ("passed", "Passed", "fa-solid fa-circle-check", {"success", "pass"}),
    ("skipped", "Skipped", "fa-solid fa-forward", {"skipped", "no-op"}),
)
OTHER = ("other", "Other", "fa-regular fa-circle", set())
# Buckets whose type groups start open however long the list is.
ATTENTION = {"failed", "warned", "other"}
# Runs with this many results or fewer open every type group.
COMPACT = 25
# A section splits into collapsible type groups only above this many rows; below it, one table.
NEST_ABOVE = 8
# A message that only repeats the status adds nothing.
ECHOES = {"ok", "pass", "success", "warn", "fail", "error", "skipped"}

TYPE_ORDER = ("model", "snapshot", "seed", "source", "test", "unit_test")
TYPE_LABELS = {
    "model": ("model", "models"),
    "snapshot": ("snapshot", "snapshots"),
    "seed": ("seed", "seeds"),
    "source": ("source", "sources"),
    "test": ("test", "tests"),
    "unit_test": ("unit test", "unit tests"),
    "analysis": ("analysis", "analyses"),
    "operation": ("operation", "operations"),
}
# dbt ends a test's unique id with a short hash of its arguments.
HASH = re.compile(r"^[0-9a-f]{10}$")


@dataclass
class TypeGroup:
    type: str
    label: str  # Plural, e.g. "models".
    count: int
    rows: list[dict[str, Any]]
    open: bool


@dataclass
class Bucket:
    key: str
    label: str
    icon: str
    count: int
    summary: str  # e.g. "14 models, 1 snapshot", or just "tests" when there's one type.
    types: list[TypeGroup]
    rows: list[dict[str, Any]]  # Every row in type order, for a section shown as one table.
    open: bool
    nested: bool  # Split into collapsible type groups.
    show_type: bool  # One table across several types, so each row says which.
    show_status: bool  # Only where the statuses differ from the heading, e.g. error versus fail.


def short_name(unique_id: str) -> str:
    """`model.shop.orders` is `orders`; a test drops its trailing hash. The type has its own group."""
    parts = unique_id.split(".")
    if len(parts) < 3:
        return unique_id
    rest = parts[2:]
    if len(rest) > 1 and HASH.match(rest[-1]):
        rest = rest[:-1]
    return ".".join(rest)


def note(node: dict[str, Any]) -> str:
    """The message column: dbt's message unless it only repeats the status, plus how many rows failed."""
    message = (node["message"] or "").strip()
    if message.lower() in ECHOES:
        message = ""
    if node["failures"]:
        failing = f"{node['failures']} failing"
        return f"{message} ({failing})" if message else failing
    return message


def _label(resource_type: str, count: int) -> str:
    singular, plural = TYPE_LABELS.get(resource_type, (resource_type, f"{resource_type}s"))
    return singular if count == 1 else plural


def _type_rank(resource_type: str) -> tuple[int, str]:
    return (
        TYPE_ORDER.index(resource_type) if resource_type in TYPE_ORDER else len(TYPE_ORDER),
        resource_type,
    )


def group(nodes: list[dict[str, Any]], step_commands: dict[int, str] | None = None) -> list[Bucket]:
    """Non-empty buckets in order, each split by resource type.

    `step_commands` maps a step's position to its command, so a result that repeats across steps can say
    which one it came from.
    """
    compact = len(nodes) <= COMPACT
    # The same result in two steps would look the same in the list; only those get a step tag.
    steps_seen: dict[str, set[int]] = {}
    for node in nodes:
        steps_seen.setdefault(node["unique_id"], set()).add(node["step"])
    repeated = {unique_id for unique_id, seen in steps_seen.items() if len(seen) > 1}
    buckets: list[Bucket] = []
    for key, label, icon, statuses in (*BUCKETS, OTHER):
        mine = [n for n in nodes if (n["status"] in statuses if statuses else _is_other(n["status"]))]
        if not mine:
            continue
        attention = key in ATTENTION
        by_type: dict[str, list[dict[str, Any]]] = {}
        for node in sorted(mine, key=lambda n: (_type_rank(n["resource_type"]), n["step"], n["unique_id"])):
            by_type.setdefault(node["resource_type"], []).append(
                {
                    **node,
                    "name": short_name(node["unique_id"]),
                    "note": note(node),
                    "repeated": node["unique_id"] in repeated,
                    "step_command": (step_commands or {}).get(node["step"]),
                }
            )
        types = [
            TypeGroup(
                type=resource_type,
                label=_label(resource_type, len(rows)),
                count=len(rows),
                rows=rows,
                # Tests are the bulk of a healthy run, so they're the part that starts closed.
                open=attention or compact or resource_type != "test",
            )
            for resource_type, rows in sorted(by_type.items(), key=lambda kv: _type_rank(kv[0]))
        ]
        nested = len(types) > 1 and len(mine) > NEST_ABOVE
        buckets.append(
            Bucket(
                key=key,
                label=label,
                icon=icon,
                count=len(mine),
                summary=types[0].label
                if len(types) == 1
                else ", ".join(f"{t.count} {t.label}" for t in types),
                types=types,
                rows=[row for t in types for row in t.rows],
                open=False,
                nested=nested,
                show_type=len(types) > 1 and not nested,
                show_status=key in ("failed", "other"),
            )
        )
    return buckets


def _is_other(status: str) -> bool:
    return not any(status in statuses for _, _, _, statuses in BUCKETS)


# What a result means, in words

NOT_GOOD = {"error", "fail", "runtime error", "warn"}


def _rows(n: int) -> str:
    return f"{n} row" + ("" if n == 1 else "s")


def _ref_name(expression: str | None) -> str | None:
    """`ref('stg_orders')` is `stg_orders`; anything else is shown as written."""
    if not expression:
        return None
    match = re.fullmatch(r"\s*ref\(\s*['\"]([^'\"]+)['\"]\s*\)\s*", expression)
    return match[1] if match else expression


def explain(node: dict[str, Any]) -> str | None:
    """One sentence on what a failing or warning test found, from its kind, column and failing count."""
    test = (node.get("detail") or {}).get("test")
    count = node.get("failures")
    if not test or not count:
        return None
    model = short_name(test["on"]) if test.get("on") else "the model"
    column = test.get("column")
    have = "has" if count == 1 else "have"
    kind = test.get("kind")
    if kind == "not_null" and column:
        return f"{_rows(count)} in {model} {have} no value in {column}."
    if kind == "unique" and column:
        return f"{column} in {model} has {count} value{'' if count == 1 else 's'} that appear more than once."
    if kind == "accepted_values" and column:
        values = test.get("values") or []
        allowed = (
            f" ({', '.join(str(v) for v in values[:6])}{', …' if len(values) > 6 else ''})" if values else ""
        )
        return f"{_rows(count)} in {model} {have} a {column} outside the accepted values{allowed}."
    if kind == "relationships" and column:
        target = _ref_name(test.get("to")) or "the related model"
        field = f".{test['field']}" if test.get("field") else ""
        return f"{_rows(count)} in {model} {have} a {column} with no match in {target}{field}."
    if kind == "singular":
        return f"The test's query returned {_rows(count)}."
    name = f"{test['namespace']}.{kind}" if test.get("namespace") else kind
    where = f" on {model}.{column}" if column else f" on {model}"
    return f"{name}{where} found {_rows(count)}."


def _severity(test: dict[str, Any]) -> str | None:
    severity = (test.get("severity") or "").lower()
    if not severity:
        return None
    warn, error = test.get("warn_if"), test.get("error_if")
    if severity == "warn":
        return f"Warn. It warns when the number of failing rows is {warn}." if warn else "Warn."
    parts = [
        f"errors when failing rows are {error}" if error else None,
        f"warns when {warn}" if warn else None,
    ]
    text = ", ".join(p for p in parts if p)
    return f"Error. It {text}." if text else "Error."


def detail_view(node: dict[str, Any]) -> dict[str, Any]:
    """Everything the opened row shows, ready to print."""
    detail = node.get("detail") or {}
    test = detail.get("test") or {}
    message = (node.get("message") or "").strip()
    show_message = node["status"] in NOT_GOOD and message and message.lower() not in ECHOES
    check = None
    if test:
        label = f"{test['namespace']}.{test['kind']}" if test.get("namespace") else test["kind"]
        if test["kind"] == "singular":
            check = "A singular test: a query in your project's tests folder."
        else:
            column = f" on {test['column']}" if test.get("column") else ""
            model = f" of {short_name(test['on'])}" if test.get("on") else ""
            check = f"{label}{column}{model}"
    timing = detail.get("timing") or {}
    return {
        "d": detail,
        "explanation": explain(node),
        "message": message if show_message else None,
        "check": check,
        "severity": _severity(test) if test else None,
        "where": test.get("where"),
        "depends_on": [short_name(u) for u in detail.get("depends_on") or []],
        # dbt v2 often reports compile and execute as one window; then the Time column already says it.
        "timing": ", ".join(f"{name} {seconds:g}s" for name, seconds in timing.items())
        if len(set(timing.values())) > 1
        else None,
    }
