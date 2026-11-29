"""MotherDuck's flight functions, called as an environment's service account.

Flights are managed through table functions such as MD_CREATE_FLIGHT and MD_LIST_FLIGHT_RUNS. Their arguments
must be literals, so values are written as quoted SQL literals here, never pasted in raw.
"""

import contextlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb

from duck_wrangler.worker.errors import RunError
from duck_wrangler.worker.motherduck import connect

PAGE = 50


def text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _map(values: dict[str, str]) -> str:
    return (
        "MAP {" + ", ".join(f"{text(k)}: {text(v)}" for k, v in values.items()) + "}::MAP(VARCHAR, VARCHAR)"
    )


def _list(values: list[str]) -> str:
    return "[" + ", ".join(text(v) for v in values) + "]::VARCHAR[]"


def _uuid(value: Any) -> str:
    return text(str(value)) + "::UUID"


def arguments(fields: dict[str, Any]) -> str:
    """Named arguments for MD_CREATE_FLIGHT or MD_UPDATE_FLIGHT, from Duck Wrangler's field names."""
    parts = []
    for key, value in fields.items():
        if key == "chart":
            parts.append(f"metadata := {_map({'chart': value})}")
        elif key == "config":
            parts.append(f"config := {_map(value)}")
        elif key == "flight_secret_names":
            parts.append(f"flight_secret_names := {_list(value)}")
        elif key == "max_runtime_sec":
            parts.append(f"max_runtime_sec := {int(value)}::UINTEGER")
        else:
            parts.append(f"{key} := {text(value)}")
    return ", ".join(parts)


class FlightAPI:
    def __init__(self, conn: duckdb.DuckDBPyConnection):
        self.conn = conn

    def _rows(self, sql: str) -> list[dict[str, Any]]:
        try:
            cursor = self.conn.execute(sql)
            columns = [d[0] for d in cursor.description or []]
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        except duckdb.Error as e:
            raise RunError(str(e).splitlines()[0]) from e

    def list_flights(self) -> list[dict[str, Any]]:
        """Every flight the account owns."""
        found: list[dict[str, Any]] = []
        while True:
            page = self._rows(
                "select flight_id, flight_name, current_version from MD_LIST_FLIGHTS("
                f'"LIMIT" := {PAGE}, "OFFSET" := {len(found)}, owner_only := true)'
            )
            found += page
            if len(page) < PAGE:
                return found

    def version(self, flight_id: Any, number: int) -> dict[str, Any]:
        rows = self._rows(
            "select * from MD_GET_FLIGHT_VERSION("
            f"flight_id := {_uuid(flight_id)}, version_number := {int(number)}::UINTEGER)"
        )
        if not rows:
            raise RunError(f"MotherDuck has no version {number} of flight {flight_id}.")
        return rows[0]

    def create(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        args = arguments({"name": name, **fields})
        return self._rows(f"select flight_id, current_version from MD_CREATE_FLIGHT({args})")[0]

    def update(self, flight_id: Any, fields: dict[str, Any]) -> dict[str, Any]:
        args = arguments(fields)
        return self._rows(
            f"select flight_id, current_version from MD_UPDATE_FLIGHT(flight_id := {_uuid(flight_id)}, {args})"
        )[0]

    def database_exists(self, name: str) -> bool:
        return bool(self._rows(f"select 1 from md_information_schema.databases where name = {text(name)}"))

    def snapshot(self, database: str, name: str) -> None:
        self._rows(f"create snapshot {ident(name)} of {ident(database)}")

    def runs(self, flight_id: Any, limit: int = 20) -> list[dict[str, Any]]:
        return self._rows(
            f'select * from MD_LIST_FLIGHT_RUNS(flight_id := {_uuid(flight_id)}, "LIMIT" := {int(limit)})'
        )

    def run(self, flight_id: Any) -> dict[str, Any]:
        return self._rows(f"select * from MD_RUN_FLIGHT(flight_id := {_uuid(flight_id)})")[0]

    def logs(self, flight_id: Any, run_number: int, limit: int) -> list[str]:
        """The run's last `limit` lines, oldest first."""
        rows = self._rows(
            "select line from MD_GET_FLIGHT_LOGS("
            f"flight_id := {_uuid(flight_id)}, run_number := {int(run_number)}::UBIGINT,"
            f' "LIMIT" := {int(limit)}, "ORDER" := \'desc\') order by line_number'
        )
        return [r["line"] or "" for r in rows]

    def queries(self, flight_id: Any, run_uuid: Any) -> list[str]:
        """The queries a run made, from MotherDuck's query history, which not every plan has."""
        tag = f"md-flights({flight_id},run_id={run_uuid})"
        rows = self._rows(
            "select query_text from md_information_schema.query_history"
            f" where (user_agent = {text(tag)} or user_agent like {text(tag + ' %')}) and error_message is null"
        )
        return [r["query_text"] or "" for r in rows]

    def publish(self, database: str, share: str | None, update_mode: str | None) -> str:
        """Make what was just written visible to the share's readers. An automatic share follows the database's
        snapshots, which can trail writes by a minute; a manual share moves only when it's updated."""
        if share and update_mode == "manual":
            self._rows(f"update share {ident(share)}")
            return f"Updated the share {share}"
        self._rows(f"create snapshot of {ident(database)}")
        return f"Took a snapshot of {database}"

    def cancel(self, flight_id: Any, run_number: int) -> None:
        self._rows(
            f"call MD_CANCEL_FLIGHT_RUN(flight_id := {_uuid(flight_id)}, run_number := {int(run_number)}::UBIGINT)"
        )


@contextlib.contextmanager
def open_api(token: str, work_dir: Path) -> Generator[FlightAPI]:
    with connect(token, work_dir) as conn:
        yield FlightAPI(conn)
