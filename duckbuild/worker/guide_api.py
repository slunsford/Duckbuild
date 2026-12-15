"""MotherDuck's guide functions, called as an environment's service account.

Guides are managed through table functions such as MD_CREATE_GUIDE and MD_UPDATE_GUIDE. Their arguments must be
literals, so values are written as quoted SQL literals here, never pasted in raw.
"""

import contextlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb

from duckbuild.worker.errors import RunError
from duckbuild.worker.flight_api import text
from duckbuild.worker.motherduck import connect

PAGE = 100
REFERENCE = (
    'STRUCT("type" VARCHAR, url VARCHAR, "schema" VARCHAR, "table" VARCHAR, "column" VARCHAR, "view" VARCHAR,'
    ' "macro" VARCHAR, uuid UUID, description VARCHAR)'
)
# What each guide function returns about a guide, besides its text.
FIELDS = "id, topic, title, description, owner_name, access, current_version"


def _uuid(value: Any) -> str:
    return text(str(value)) + "::UUID"


def _references(refs: list[dict[str, str]]) -> str:
    """A list of references, each cast on its own, so references naming different fields can sit together."""
    items = ", ".join(
        "{" + ", ".join(f"{text(k)}: {text(v)}" for k, v in ref.items()) + f"}}::{REFERENCE}" for ref in refs
    )
    return f"[{items}]::{REFERENCE}[]"


def _grantees(grantees: list[tuple[str, str]]) -> str:
    """ROLE and USER grantees, each name quoted as an identifier."""
    return ", ".join(f"{kind.upper()} " + '"' + name.replace('"', '""') + '"' for kind, name in grantees)


class GuideAPI:
    def __init__(self, conn: duckdb.DuckDBPyConnection):
        self.conn = conn

    def _rows(self, sql: str) -> list[dict[str, Any]]:
        try:
            cursor = self.conn.execute(sql)
            columns = [d[0] for d in cursor.description or []]
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        except duckdb.Error as e:
            raise RunError(str(e).splitlines()[0]) from e

    def whoami(self) -> str:
        return self._rows("select current_user as name")[0]["name"]

    def list_guides(self, topic: str | None) -> list[dict[str, Any]]:
        """The guides the account can see in a topic, or without one. Others' guides shared with the organization
        are among them, so each has its owner."""
        found: list[dict[str, Any]] = []
        where = f"topic := {text(topic)}, " if topic else ""
        while True:
            page = self._rows(
                f'select {FIELDS} from MD_LIST_GUIDES({where}"limit" := {PAGE}, "offset" := {len(found)})'
            )
            found += page
            if len(page) < PAGE:
                break
        return [g for g in found if (g["topic"] or None) == topic]

    def get(self, guide_id: Any) -> dict[str, Any]:
        rows = self._rows(
            f'select {FIELDS}, content, "references" from MD_GET_GUIDE(id := {_uuid(guide_id)})'
        )
        if not rows:
            raise RunError(f"MotherDuck has no guide {guide_id}.")
        return rows[0]

    def create(self, fields: dict[str, Any], external_id: str, comment: str) -> dict[str, Any]:
        args = [
            f"title := {text(fields['title'])}",
            f"content := {text(fields['content'])}",
            f"access := {text(fields['access'])}",
            f"external_id := {text(external_id)}",
            f"change_comment := {text(comment)}",
        ]
        if fields.get("topic"):
            args.append(f"topic := {text(fields['topic'])}")
        if fields.get("description"):
            args.append(f"description := {text(fields['description'])}")
        if fields.get("references"):
            args.append(f'"references" := {_references(fields["references"])}')
        return self._rows(f"select {FIELDS} from MD_CREATE_GUIDE({', '.join(args)})")[0]

    def update(
        self,
        guide_id: Any,
        content: str,
        references: list[dict[str, str]] | None,
        external_id: str,
        comment: str,
    ) -> dict[str, Any]:
        """Append a version with this text, and these references when given (otherwise the last version's)."""
        args = [
            f"id := {_uuid(guide_id)}",
            f"content := {text(content)}",
            f"external_id := {text(external_id)}",
            f"change_comment := {text(comment)}",
        ]
        if references is not None:
            args.append(f'"references" := {_references(references)}')
        return self._rows(f"select {FIELDS} from MD_UPDATE_GUIDE({', '.join(args)})")[0]

    def update_metadata(self, guide_id: Any, fields: dict[str, Any]) -> None:
        args = [f"id := {_uuid(guide_id)}"]
        args += [f"{k} := {text(fields[k])}" for k in ("title", "description", "topic") if k in fields]
        self._rows(f"select id from MD_UPDATE_GUIDE_METADATA({', '.join(args)})")

    def set_access(self, guide_id: Any, access: str) -> None:
        self._rows(f"select id from MD_SET_GUIDE_ACCESS(id := {_uuid(guide_id)}, access := {text(access)})")

    def grant(self, guide_id: Any, grantees: list[tuple[str, str]]) -> None:
        """Let these roles and users read the guide: each a (role or user, name)."""
        self._rows(f"GRANT READ ON GUIDE {text(str(guide_id))} TO {_grantees(grantees)}")

    def delete(self, guide_id: Any) -> None:
        self._rows(f"select success from MD_DELETE_GUIDE(id := {_uuid(guide_id)})")


@contextlib.contextmanager
def open_api(token: str, work_dir: Path) -> Generator[GuideAPI]:
    with connect(token, work_dir) as conn:
        yield GuideAPI(conn)
