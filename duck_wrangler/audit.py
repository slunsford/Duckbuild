"""The audit log: every config change and every reconcile operation, with who and when."""

from typing import Any

from psycopg.types.json import Jsonb

from duck_wrangler.db import Conn


def record(
    conn: Conn,
    actor_id: int | None,
    action: str,
    target_type: str | None = None,
    target_id: str | int | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "insert into audit_log (actor_id, action, target_type, target_id, detail)"
        " values (%s, %s, %s, %s, %s)",
        (actor_id, action, target_type, None if target_id is None else str(target_id), Jsonb(detail or {})),
    )
