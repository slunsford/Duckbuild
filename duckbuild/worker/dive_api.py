"""MotherDuck's dive functions, called as an environment's service account.

Dives are managed through table functions such as MD_CREATE_DIVE and MD_UPDATE_DIVE_CONTENT, and shared with
GRANT READ ON DIVE. Their arguments must be literals, so values are written as quoted SQL literals here, never
pasted in raw.
"""

import contextlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb

from duckbuild.worker.errors import RunError
from duckbuild.worker.flight_api import text
from duckbuild.worker.guide_api import _grantees
from duckbuild.worker.motherduck import connect

PAGE = 100
RESOURCE = "STRUCT(url VARCHAR, alias VARCHAR)"
# What each dive function returns about a dive, besides its source.
FIELDS = "id, title, description, owner_name, current_version, status, status_applies_to_version"


def _uuid(value: Any) -> str:
    return text(str(value)) + "::UUID"


def _resources(resources: list[dict[str, str]]) -> str:
    items = ", ".join(f"{{url: {text(r['url'])}, alias: {text(r['alias'])}}}" for r in resources)
    return f"[{items}]::{RESOURCE}[]"


class DiveAPI:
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

    def list_dives(self) -> list[dict[str, Any]]:
        """The dives the account owns."""
        found: list[dict[str, Any]] = []
        while True:
            page = self._rows(
                f'select {FIELDS} from MD_LIST_DIVES("limit" := {PAGE}, "offset" := {len(found)})'
            )
            found += page
            if len(page) < PAGE:
                return found

    def get(self, dive_id: Any) -> dict[str, Any]:
        """The dive, its current source and resources, and who it's shared with: organization when the
        organization can open it, otherwise owner."""
        rows = self._rows(
            f"select {FIELDS}, content, version_required_resources as required_resources"
            f" from MD_GET_DIVE(id := {_uuid(dive_id)})"
        )
        if not rows:
            raise RunError(f"MotherDuck has no dive {dive_id}.")
        grantees = self._rows(f"select grantee_type from MD_LIST_DIVE_GRANTEES({_uuid(dive_id)})")
        shared = any(str(g["grantee_type"]).lower() == "organization" for g in grantees)
        return {**rows[0], "access": "organization" if shared else "owner"}

    def create(
        self, title: str, description: str, content: str, resources: list[dict[str, str]]
    ) -> dict[str, Any]:
        args = [
            f"title := {text(title)}",
            f"description := {text(description)}",
            f"content := {text(content)}",
            f"required_resources := {_resources(resources)}",
        ]
        return self._rows(f"select id, current_version from MD_CREATE_DIVE({', '.join(args)})")[0]

    def update(
        self, dive_id: Any, content: str, resources: list[dict[str, str]], version_description: str
    ) -> int:
        """Append a version with this source and these resources. Returns its number."""
        args = [
            f"id := {_uuid(dive_id)}",
            f"content := {text(content)}",
            f"description := {text(version_description)}",
            f"required_resources := {_resources(resources)}",
        ]
        return int(self._rows(f"select version from MD_UPDATE_DIVE_CONTENT({', '.join(args)})")[0]["version"])

    def update_metadata(self, dive_id: Any, fields: dict[str, Any]) -> None:
        args = [f"id := {_uuid(dive_id)}"]
        args += [f"{k} := {text(fields[k])}" for k in ("title", "description") if k in fields]
        self._rows(f"select id from MD_UPDATE_DIVE_METADATA({', '.join(args)})")

    def set_status(self, dive_id: Any, status: str, version: int) -> None:
        self._rows(
            f"select id from MD_UPDATE_DIVE_STATUS(id := {_uuid(dive_id)}, status := {text(status)},"
            f" version := {int(version)})"
        )

    def set_access(self, dive_id: Any, access: str) -> None:
        """Share the dive with the organization, or take the organization's grant away. Grants to users and roles,
        made in MotherDuck, are left alone."""
        if access == "organization":
            self._rows(f"GRANT READ ON DIVE {text(str(dive_id))} TO ORGANIZATION")
        else:
            self._rows(f"REVOKE READ ON DIVE {text(str(dive_id))} FROM ORGANIZATION")

    def grant(self, dive_id: Any, grantees: list[tuple[str, str]]) -> None:
        """Let these roles and users open the dive: each a (role or user, name)."""
        self._rows(f"GRANT READ ON DIVE {text(str(dive_id))} TO {_grantees(grantees)}")

    def delete(self, dive_id: Any) -> None:
        self._rows(f"select success from MD_DELETE_DIVE(id := {_uuid(dive_id)})")


@contextlib.contextmanager
def open_api(token: str, work_dir: Path) -> Generator[DiveAPI]:
    with connect(token, work_dir) as conn:
        yield DiveAPI(conn)
