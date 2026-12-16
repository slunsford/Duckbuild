"""Data diffs as stored: written by the worker when a pull request run finishes, read by the UI, comment and API."""

from typing import Any

from psycopg.types.json import Jsonb

from duckbuild.db import Conn

# Most interesting first: what errored, what changed, what's new or gone, then what's the same.
ORDER = {"error": 0, "compared": 1, "added": 2, "removed": 3, "skipped": 4}
COLUMNS = (
    "unique_id, name, change, base_relation, head_relation, primary_key, key_source, base_rows, head_rows,"
    " added_rows, removed_rows, changed_rows, matched_rows, columns, samples, note, raw, head_read"
)


def store(
    conn: Conn,
    run_id: int,
    status: str,
    *,
    base_run_id: int | None = None,
    note: str | None = None,
    models: list[dict[str, Any]] | None = None,
) -> None:
    with conn.transaction():
        conn.execute("delete from data_diffs where run_id = %s", (run_id,))
        conn.execute(
            "insert into data_diffs (run_id, status, base_run_id, note) values (%s, %s, %s, %s)",
            (run_id, status, base_run_id, note),
        )
        with conn.cursor() as cur:
            cur.executemany(
                f"insert into data_diff_models (run_id, {COLUMNS}) values"
                " (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        run_id,
                        m["unique_id"],
                        m["name"],
                        m["change"],
                        _relation(m.get("base_relation")),
                        _relation(m.get("head_relation")),
                        m.get("primary_key"),
                        m.get("key_source") if m.get("primary_key") else None,
                        m.get("base_rows"),
                        m.get("head_rows"),
                        m.get("added_rows"),
                        m.get("removed_rows"),
                        m.get("changed_rows"),
                        m.get("matched_rows"),
                        Jsonb(m.get("columns") or []),
                        Jsonb(m.get("samples") or {}),
                        m.get("note"),
                        bool(m.get("raw")),
                        _relation(m.get("head_read")),
                    )
                    for m in models or []
                ],
            )


def _relation(rel: list[str] | str | None) -> str | None:
    return ".".join(rel) if isinstance(rel, list) else rel


def differs(m: dict[str, Any]) -> bool:
    """Whether a model's data changed: rows added, removed or changed, a column added, dropped or retyped."""
    if m["change"] in ("added", "removed"):
        return True
    if m["change"] != "compared":
        return False
    if any(m.get(k) for k in ("added_rows", "removed_rows", "changed_rows")):
        return True
    if m.get("base_rows") != m.get("head_rows"):
        return True
    return any(c["base_type"] != c["head_type"] for c in m.get("columns") or [])


def column_changes(m: dict[str, Any]) -> list[str]:
    """Columns added, dropped or retyped, in words."""
    out = []
    for c in m["columns"]:
        if c["base_type"] is None:
            out.append(f"{c['name']} added")
        elif c["head_type"] is None:
            out.append(f"{c['name']} dropped")
        elif c["base_type"] != c["head_type"]:
            out.append(f"{c['name']} {c['base_type']} → {c['head_type']}")
    return out


def only_newer(m: dict[str, Any]) -> bool:
    """Whether all a model or raw table changed is rows it gained, which newer data at the source would do too."""
    return not (
        m.get("removed_rows") or m.get("changed_rows") or m["column_changes"] or m["change"] != "compared"
    )


# Said where flights loaded what's compared.
NEWER = "Flights also load what's new at the source, so added rows may only be newer data."


def load(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """The run's diff with its models, most interesting first, after any raw tables its flights loaded. None if the
    run has none."""
    diff = conn.execute(
        "select run_id, status, base_run_id, (select number from runs where id = base_run_id) as base_run_number,"
        " note, created_at, save_run_id, saved_to, saved_tables from data_diffs where run_id = %s",
        (run_id,),
    ).fetchone()
    if diff is None:
        return None
    models = conn.execute(f"select {COLUMNS} from data_diff_models where run_id = %s", (run_id,)).fetchall()
    for m in models:
        for c in m["columns"]:
            c.setdefault("skipped", None)  # Diffs made before columns could be skipped.
        m["differs"] = differs(m)
        m["column_changes"] = column_changes(m) if m["change"] == "compared" else []
    loaded = any(m["raw"] for m in models)
    models.sort(
        key=lambda m: (
            not m["raw"],
            ORDER.get(m["change"], 9),
            not m["differs"],
            # What flights loaded is in all of it, so what can't be just newer data comes first.
            loaded and only_newer(m),
            m["name"],
        )
    )
    return {
        **diff,
        "models": models,
        "counts": _counts([m for m in models if not m["raw"]]),
        "raw_counts": _counts([m for m in models if m["raw"]]) if loaded else None,
    }


def _counts(models: list[dict[str, Any]]) -> dict[str, int]:
    compared = [m for m in models if m["change"] == "compared"]
    return {
        "compared": len(compared),
        "changed": sum(1 for m in compared if m["differs"]),
        "added": sum(1 for m in models if m["change"] == "added"),
        "removed": sum(1 for m in models if m["change"] == "removed"),
        "errors": sum(1 for m in models if m["change"] == "error"),
        "skipped": sum(1 for m in models if m["change"] == "skipped"),
    }


def headline(diff: dict[str, Any]) -> str:
    """One line for the whole diff, as the check run and the comment say it."""
    if diff["status"] != "compared":
        return diff["note"] or "No data diff."
    if not diff["models"]:
        return "No models were built to compare."
    raw = _headline(diff["raw_counts"], "raw table") if diff["raw_counts"] else ""
    return "; ".join(filter(None, [raw, _headline(diff["counts"], "model")]))


def _headline(c: dict[str, int], noun: str) -> str:
    parts = []
    if c["compared"]:
        parts.append(
            f"{c['changed']} of {c['compared']} {noun}{'s' if c['compared'] != 1 else ''} changed"
            if c["changed"]
            else f"No changes in {c['compared']} {noun}{'s' if c['compared'] != 1 else ''}"
        )
    if c["added"]:
        parts.append(f"{c['added']} new")
    if c["removed"]:
        parts.append(f"{c['removed']} removed")
    if c["errors"]:
        parts.append(f"{c['errors']} couldn't be compared")
    if c["skipped"]:
        parts.append(f"{c['skipped']} not compared")
    return ", ".join(parts)


def signed(n: int) -> str:
    return f"+{n:,}" if n > 0 else f"{n:,}" if n < 0 else "0"


def rows_summary(m: dict[str, Any]) -> str:
    """'1,200 → 1,250 (+50)', or one count when they're the same."""
    if m["base_rows"] is None or m["head_rows"] is None:
        return ""
    if m["base_rows"] == m["head_rows"]:
        return f"{m['head_rows']:,}"
    return f"{m['base_rows']:,} → {m['head_rows']:,} ({signed(m['head_rows'] - m['base_rows'])})"


# How the run page draws a model


def bar(m: dict[str, Any]) -> list[dict[str, Any]]:
    """The model's rows on either side, split by what happened to them, each with its share in percent."""
    added, removed, changed = (m[k] or 0 for k in ("added_rows", "removed_rows", "changed_rows"))
    same = max((m["head_rows"] or 0) - added - changed, 0)
    total = same + added + removed + changed
    parts = [("added", added), ("changed", changed), ("removed", removed), ("unchanged", same)]
    return [{"kind": k, "rows": n, "share": 100 * n / total} for k, n in parts if n]


def changed_columns(m: dict[str, Any]) -> list[dict[str, Any]]:
    """Only the columns that changed: added, removed and retyped ones, then those with changed values, most first.

    Each has the share of matched rows it changed in and, if the samples have one, a value before and after."""
    examples: dict[str, dict[str, Any]] = {}
    for row in m["samples"].get("changed") or []:
        for v in row["values"]:
            examples.setdefault(v["column"], v)
    out = []
    for c in m["columns"]:
        if c["base_type"] is None:
            kind = "added"
        elif c["head_type"] is None:
            kind = "removed"
        elif c["base_type"] != c["head_type"]:
            kind = "retyped"
        elif c["changed"]:
            kind = "changed"
        else:
            continue
        share = 100 * (c["changed"] or 0) / m["matched_rows"] if m["matched_rows"] else 0
        out.append({**c, "kind": kind, "share": share, "example": examples.get(c["name"])})
    order = ["added", "removed", "retyped", "changed"]
    return sorted(out, key=lambda c: (order.index(c["kind"]), -(c["changed"] or 0)))


def changed_rows(m: dict[str, Any]) -> dict[str, Any]:
    """The sampled changed rows as a table: the columns that changed in any of them, and each row's changes by column."""
    rows = [
        {"key": r["key"], "cells": {v["column"]: v for v in r["values"]}}
        for r in m["samples"].get("changed") or []
    ]
    seen = {name for r in rows for name in r["cells"]}
    return {"columns": [c["name"] for c in m["columns"] if c["name"] in seen], "rows": rows}


def save_blocker(conn: Conn, run_id: int) -> str | None:
    """Why a run's diff can't be saved to MotherDuck now, in a sentence, or None if it can.

    Only the latest run of a job for an open pull request can be saved: the tables it compares are the ones its
    build left, which a newer run or the pull request's cleanup replaces.
    """
    row = conn.execute(
        "select r.id, r.job_id, r.project_id, r.pr_number, r.status::text as status, d.status as diff_status,"
        " pr.state, (select max(id) from runs x where x.project_id = r.project_id and x.pr_number = r.pr_number"
        "   and x.job_id = r.job_id and x.kind = 'job') as latest"
        " from runs r join data_diffs d on d.run_id = r.id"
        " left join pull_requests pr on pr.project_id = r.project_id and pr.number = r.pr_number where r.id = %s",
        (run_id,),
    ).fetchone()
    if row is None or row["pr_number"] is None:
        return "Only a pull request run's data diff can be saved."
    if row["diff_status"] != "compared":
        return "This run has no compared models to save."
    stored = load(conn, run_id)
    if stored is None or not any(m["change"] == "compared" and m["differs"] for m in stored["models"]):
        return "No model's data changed, so there's nothing to save."
    if row["state"] != "open":
        return "The pull request is closed, so its build has been cleaned up."
    if row["latest"] != row["id"]:
        return "A newer run of this job has built the pull request since, so only its diff can be saved."
    return None


def pending_save(conn: Conn, run_id: int) -> int | None:
    """The save run already queued or running for this diff, if any."""
    row = conn.execute(
        "select r.id from data_diffs d join runs r on r.id = d.save_run_id"
        " where d.run_id = %s and r.status in ('queued', 'running')",
        (run_id,),
    ).fetchone()
    return row["id"] if row else None
