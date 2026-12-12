"""MotherDuck's flight functions, called as an environment's service account.

Flights are managed through table functions such as MD_CREATE_FLIGHT and MD_LIST_FLIGHT_RUNS. Their arguments
must be literals, so values are written as quoted SQL literals here, never pasted in raw.
"""

import contextlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import duckdb

from duckbuild.worker.errors import RunError
from duckbuild.worker.motherduck import connect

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
    """Named arguments for MD_CREATE_FLIGHT or MD_UPDATE_FLIGHT, from Duckbuild's field names."""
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
                "select flight_id, flight_name, current_version, schedule_cron, schedule_status from MD_LIST_FLIGHTS("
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

    def set_schedule(self, flight_id: Any, cron: str) -> None:
        """Set the flight's cron, or clear it with "". Only the schedule changes, so no new version is made."""
        self._rows(
            f"select flight_id from MD_UPDATE_FLIGHT(flight_id := {_uuid(flight_id)}, schedule_cron := {text(cron)})"
        )

    def delete(self, flight_id: Any) -> None:
        self._rows(f"call MD_DELETE_FLIGHT(flight_id := {_uuid(flight_id)})")

    def grantees(self, flight_id: Any) -> list[dict[str, Any]]:
        """Who besides its owner holds a privilege on the flight: grantee_name, grantee_type and privilege."""
        return self._rows(
            f"select grantee_name, grantee_type, privilege from MD_LIST_FLIGHT_GRANTEES({_uuid(flight_id)})"
        )

    def grant(self, flight_id: Any, grantee: tuple[str, str], revoke: bool = False) -> None:
        """Grant or revoke Run on the flight. Names are checked to be plain identifiers before they get here."""
        kind, name = grantee
        target = "ORGANIZATION" if kind == "organization" else f"{kind.upper()} {ident(name)}"
        verb, preposition = ("REVOKE", "FROM") if revoke else ("GRANT", "TO")
        self._rows(f"{verb} RUN ON FLIGHT {text(str(flight_id))} {preposition} {target}")

    def secret_names(self) -> set[str]:
        """The names of the secrets stored in the account, never their values."""
        rows = self._rows("select name from duckdb_secrets() where storage = 'motherduck'")
        return {r["name"].lower() for r in rows}

    def database_exists(self, name: str) -> bool:
        return bool(self._rows(f"select 1 from md_information_schema.databases where name = {text(name)}"))

    def snapshot(self, database: str, name: str) -> None:
        self._rows(f"create snapshot {ident(name)} of {ident(database)}")

    def latest_snapshot_name(self, database: str) -> str | None:
        rows = self._rows(
            "select snapshot_name from md_information_schema.database_snapshots"
            f" where database_name = {text(database)} order by created_ts desc limit 1"
        )
        return (rows[0]["snapshot_name"] or None) if rows else None

    def named_snapshots(self, database: str, prefix: str) -> list[dict[str, Any]]:
        """The database's snapshots whose names start with `prefix`, with when each was taken (created_ts)."""
        return self._rows(
            "select snapshot_name, created_ts from md_information_schema.database_snapshots"
            f" where database_name = {text(database)} and starts_with(snapshot_name, {text(prefix)})"
        )

    def unname_snapshot(self, database: str, name: str) -> None:
        """Take a snapshot's name away. It deletes nothing: the snapshot falls back under the usual retention."""
        self._rows(f"alter snapshot {ident(database)}.{ident(name)} set snapshot_name = ''")

    def clone(self, source: str, name: str) -> None:
        """A zero-copy clone of a database the account owns."""
        self._rows(f"create database {ident(name)} from {ident(source)}")

    def create_database(self, name: str) -> None:
        self._rows(f"create database {ident(name)}")

    def drop_database(self, name: str) -> None:
        self._rows(f"drop database if exists {ident(name)}")

    def runs(self, flight_id: Any, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        """The flight's runs, newest first, skipping the newest `offset`."""
        return self._rows(
            f"select * from MD_LIST_FLIGHT_RUNS(flight_id := {_uuid(flight_id)},"
            f' "LIMIT" := {int(limit)}, "OFFSET" := {int(offset)})'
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
