"""A run's timeline: when each node of its dbt steps started and finished, for the run page's chart.

The page packs the bars into lanes itself, each in the first lane free when it starts, so there are as many lanes as
nodes ever ran at once. A node still running has no end; one that never finished (its step was killed or cancelled)
ends when its step did.
"""

from datetime import UTC, datetime
from typing import Any

from duckbuild.db import Conn
from duckbuild.web.results import short_name


def _ms(moment: datetime | None) -> int | None:
    return round(moment.timestamp() * 1000) if moment else None


def build(conn: Conn, run_id: int, step_names: dict[int, str]) -> dict[str, Any] | None:
    """The chart's data, or None while no node has started. `step_names` are the steps as the page shows them."""
    rows = conn.execute(
        "select n.step, n.unique_id, n.resource_type, n.status, n.started_at, n.finished_at"
        " from run_nodes n where n.run_id = %(run)s and n.started_at is not null"
        " union all"
        " select s.step, s.unique_id, s.resource_type,"
        "   case when st.finished_at is null then 'running' else 'cancelled' end, s.started_at, st.finished_at"
        " from run_node_starts s join run_steps st on st.run_id = s.run_id and st.position = s.step"
        " where s.run_id = %(run)s and not exists (select 1 from run_nodes n"
        "   where n.run_id = s.run_id and n.step = s.step and n.unique_id = s.unique_id and n.started_at is not null)"
        " order by 5, 2",
        {"run": run_id},
    ).fetchall()
    if not rows:
        return None
    return {
        "now": _ms(datetime.now(UTC)),
        "steps": [
            {"step": step, "label": step_names.get(step) or f"Step {step}"}
            for step in sorted({r["step"] for r in rows})
        ],
        "nodes": [
            {
                "step": r["step"],
                "id": r["unique_id"],
                "name": short_name(r["unique_id"]),
                "type": r["resource_type"],
                "status": r["status"],
                "start": _ms(r["started_at"]),
                "end": _ms(r["finished_at"]),
            }
            for r in rows
        ],
    }
