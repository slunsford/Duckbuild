"""A run's node results, grouped for the run page: by outcome, then by resource type.

What needs a look comes first and stays open (failures, warnings); the bulk of
passing models and tests is a count until someone opens it. A small run has
nothing worth hiding, so everything is open.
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
# Buckets that stay open however long the list is.
ATTENTION = {"failed", "warned", "other"}
# Runs with this many results or fewer show everything.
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


def group(nodes: list[dict[str, Any]]) -> list[Bucket]:
    """Non-empty buckets in order, each split by resource type."""
    compact = len(nodes) <= COMPACT
    buckets: list[Bucket] = []
    for key, label, icon, statuses in (*BUCKETS, OTHER):
        mine = [n for n in nodes if (n["status"] in statuses if statuses else _is_other(n["status"]))]
        if not mine:
            continue
        attention = key in ATTENTION
        by_type: dict[str, list[dict[str, Any]]] = {}
        for node in sorted(mine, key=lambda n: (_type_rank(n["resource_type"]), n["step"], n["unique_id"])):
            by_type.setdefault(node["resource_type"], []).append(
                {**node, "name": short_name(node["unique_id"]), "note": note(node)}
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
                open=attention or compact,
                nested=nested,
                show_type=len(types) > 1 and not nested,
                show_status=key in ("failed", "other"),
            )
        )
    return buckets


def _is_other(status: str) -> bool:
    return not any(status in statuses for _, _, _, statuses in BUCKETS)
