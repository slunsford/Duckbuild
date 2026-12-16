"""What a pull request's run of a flight did, for its CI job's check: the rows each table got beside production's, what
a job building what landed would build from it, progress lines that won't be read as intended, and whether a failure looks
like the source's rather than the change's."""

import re
from pathlib import Path
from typing import Any

from duckbuild import flight_charts, flights, landings, run_artifacts, runs
from duckbuild.db import Conn

# A log this long is close enough to the limit to warn about.
NEAR_LIMIT = flights.LOG_LINES * 9 // 10
# The most tables, or names in one sentence, listed for a flight.
SHOWN = 30
PASSED = ("succeeded", "stopped at the limit")

# What an error from outside the flight says, most telling first.
EXTERNAL = (
    (
        "rate limit",
        r"rate.?limit|too many requests|request limit reached|quota exceeded|\b(?:http|status)\W+(?:code\W+)?429\b",
    ),
    (
        "server error at the source",
        r"\b5\d\d server error|internal server error|bad gateway|service (?:temporarily )?unavailable"
        r"|\b(?:http|status)\W+(?:code\W+)?5\d\d\b",
    ),
    (
        "authentication error",
        r"\b401 client error|\bunauthorized\b|invalid_grant|authentication failed"
        r"|(?:token|credentials?|session|api key) (?:has |have |is |are )?expired"
        r"|\b(?:http|status)\W+(?:code\W+)?401\b",
    ),
    (
        "timeout or lost connection",
        r"\btimed out\b|(?:connect|read|gateway) ?time-?out|connection (?:refused|reset|aborted)"
        r"|name resolution|failed to resolve",
    ),
)
EXTERNAL_RES = tuple((label, re.compile(pattern, re.IGNORECASE)) for label, pattern in EXTERNAL)


def external(log: str | None) -> str | None:
    """What kind of outside failure the end of a failed run's log looks like, if any. With a traceback, only its
    last exception's message counts: a rate limit the flight got past isn't why it failed."""
    lines = (log or "").splitlines()
    start = next(
        (i for i in reversed(range(len(lines))) if "Traceback (most recent call last)" in lines[i]), None
    )
    if start is None:
        lines = lines[-10:]
    else:
        lines = [line for line in lines[start + 1 :] if line and not line[0].isspace()]
    text = "\n".join(lines)
    return next((label for label, pattern in EXTERNAL_RES if pattern.search(text)), None)


def warnings(log: str | None, truncated: bool, chart: str, succeeded: bool) -> list[str]:
    """Progress lines in a run's log that Duckbuild or MotherDuck's Flight Explainer won't read as intended."""
    log = log or ""
    out: list[str] = []
    events = flights.events(log)
    if "@flight-run" in log and landings.effects(log, "x") is None:
        out.append(
            "The log has @flight-run lines, but none says which table it wrote, so a job building what landed can't narrow"
            " its build by them."
            if events
            else "The log mentions @flight-run, but no line starts with it, so its progress isn't read."
        )
    uncounted: set[str] = set()
    shared: set[str] = set()
    for step in landings.steps(log, "x"):
        names = [t.removeprefix("x.") for t in step["tables"]]
        if step["status"] != "ok" or not names:
            continue
        if step["rows"] is None:
            uncounted.update(names)
        elif step["rows"] != "0" and len(names) > 1:
            shared.update(names)
    if uncounted:
        out.append(f"No rows= for {_list(uncounted)}, so a build counts each as loaded on every run.")
    if shared:
        out.append(
            f"One rows= count covers several of {_list(shared)}, so a build counts each of them as loaded."
        )
    lines = len(log.splitlines())
    if truncated:
        out.append(
            f"The log is over {flights.LOG_LINES:,} lines, so the tables it says it wrote aren't read."
        )
    elif lines >= NEAR_LIMIT:
        out.append(
            f"The log has {lines:,} lines. Over {flights.LOG_LINES:,}, the tables it says it wrote aren't read."
        )
    declared = flight_charts.parse(chart)
    logged = set(flight_charts.steps(log))
    if declared and logged:
        if missing := logged - set(declared.nodes):
            out.append(f"Logged but not in chart.mmd: {_list(missing)}.")
        # A step on a branch that wasn't taken rightly logs nothing, and a cut-short log may have lost its line.
        silent = set(declared.nodes) - logged
        if succeeded and not declared.branches and not truncated and silent:
            out.append(f"In chart.mmd but never logged: {_list(silent)}.")
    return out


def _list(names: Any) -> str:
    names = sorted(names)
    more = f" and {len(names) - SHOWN} more" if len(names) > SHOWN else ""
    return ", ".join(names[:SHOWN]) + more


def shown_status(row: dict[str, Any]) -> str:
    """A pull request run's status as its check says it."""
    if row["status"] == "error":
        return "timed out"
    return "stopped at the limit" if row["passed"] and row["status"] == "interrupted" else row["status"]


def outcome(
    conn: Conn,
    artifacts_dir: Path,
    env: dict[str, Any],
    check_run: int,
    row: dict[str, Any],
    chart: str,
    clone: str,
) -> dict[str, Any]:
    """A pull request run (a row of pull_request_flight_runs) as its check reports it, beside production's runs."""
    database = env["raw_database"]
    status = shown_status(row)
    log = row["log"]
    latest = _production(conn, env, row["name"], ["succeeded", "failed", "interrupted"])
    good = _production(conn, env, row["name"], ["succeeded"])
    return {
        "id": row["id"],
        "run_number": row["run_number"],
        # The check that ran it: an earlier one's, when nothing it runs with has changed since.
        "check_run": row["run_id"],
        "check_run_number": runs.numbered(conn, row["run_id"])["number"],
        "reused": row["run_id"] != check_run,
        "status": status,
        "error": row["error"],
        "tail": (log or "").splitlines()[-10:],
        **_size(row),
        "known": row["wrote"] is not None,
        "no_rows": [_short(t) for t in row["empty"] or []],
        "tables": _tables(row, good, clone, database),
        "builds": _builds(conn, artifacts_dir, env, row) if status == "succeeded" else [],
        "environment": env["name"],
        "production": {"status": latest["status"], **(_size(good) if good else {})} if latest else None,
        "external": None if row["passed"] else external("\n".join(filter(None, [log, row["error"]]))),
        "warnings": warnings(log, row["log_truncated"], chart, status == "succeeded"),
    }


def _production(conn: Conn, env: dict[str, Any], name: str, statuses: list[str]) -> dict[str, Any] | None:
    return conn.execute(
        "select r.* from flight_runs r join flights f on f.id = r.flight_id"
        " where f.environment_id = %s and f.name = %s and r.motherduck_flight_id = f.flight_id"
        " and (f.raw_since is null or r.created_at >= f.raw_since) and r.status = any(%s) and r.run_number is not null"
        " order by r.run_number desc limit 1",
        (env["id"], name, statuses),
    ).fetchone()


def _size(run: dict[str, Any]) -> dict[str, Any]:
    ran = run["started_at"] and run["ended_at"]
    return {
        "seconds": (run["ended_at"] - run["started_at"]).total_seconds() if ran else None,
        "lines": len((run["log"] or "").splitlines()),
        "truncated": run["log_truncated"],
    }


def _short(table: str) -> str:
    return table.split(".", 1)[1]


def _rows(run: dict[str, Any] | None, wrote: list[str] | None, clone: str, database: str) -> dict[str, str]:
    """The rows a run's log says each table got, as they're shown."""
    if run is None:
        return {}
    counts = {} if run["log_truncated"] else landings.counts(run["log"], clone)
    counts = {landings.as_own(t, clone, database): n for t, n in counts.items()}
    return {_short(t): f"{n:,}" if (n := counts.get(t)) is not None else "No count" for t in wrote or []}


def _tables(
    row: dict[str, Any], production: dict[str, Any] | None, clone: str, database: str
) -> list[dict[str, str]]:
    ours = _rows(row, row["wrote"], clone, database)
    theirs: dict[str, str] = {}
    if production is not None:
        # An unwatched flight's runs don't record what they wrote, but their logs still say.
        wrote = production["wrote"]
        if wrote is None and not production["log_truncated"]:
            wrote = landings.in_database(landings.effects(production["log"], database), database)
        theirs = _rows(production, wrote, database, database)
    return [
        {"name": t, "rows": ours.get(t, "—"), "production": theirs.get(t, "—")}
        for t in sorted({*ours, *theirs})
    ]


def _builds(
    conn: Conn, artifacts_dir: Path, env: dict[str, Any], row: dict[str, Any]
) -> list[dict[str, Any]]:
    """What each job that builds what lands in the environment's raw database would build from this run: dbt sources,
    or None for everything."""
    out: list[dict[str, Any]] = []
    for job in conn.execute(
        "select j.id, j.name from jobs j where j.enabled and j.landed_only and (j.environment_id = %(id)s"
        " or exists (select 1 from environment_sources s where s.environment_id = j.environment_id"
        "   and s.reads_from_id = %(id)s)) order by lower(j.name)",
        {"id": env["id"]},
    ).fetchall():
        sources: list[str] | None = None
        if row["wrote"] is not None:
            loaded = sorted(set(row["wrote"]) - set(row["empty"] or []))
            build = landings.state_run(conn, job["id"])
            if not loaded:
                sources = []
            elif build is not None:
                manifest = run_artifacts.run_dir(artifacts_dir, build) / "manifest.json"
                found = landings.selectors(manifest, loaded, [(env["raw_database"], env["source_name"])])
                if found is not None:
                    sources = [s.removeprefix("source:").removesuffix("+") for s in found[0]]
        out.append({"job": job["name"], "sources": sources})
    return out


# In words, for the log, the check run, the comment and the run's page


def took(seconds: float) -> str:
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes}m {rest}s" if minutes else f"{rest}s"


def _size_words(size: dict[str, Any]) -> str:
    lines = f"{flights.LOG_LINES:,}+" if size["truncated"] else f"{size['lines']:,}"
    words = f"{lines} log line{'s' if lines != '1' else ''}"
    return f"{took(size['seconds'])}, {words}" if size["seconds"] is not None else words


def status_words(run: dict[str, Any]) -> str:
    """How a pull request run went, in a few words."""
    words = run["status"].capitalize()
    if run.get("external"):
        words += f", possibly external ({run['external']})"
    if run.get("reused"):
        words += f" in run #{run['check_run_number']}"
    if n := len(run.get("warnings") or []):
        words += f", {n} warning{'s' if n != 1 else ''}"
    return words


def beside(run: dict[str, Any]) -> str:
    """The environment whose runs a pull request run is compared with: its CI job's."""
    return run.get("environment") or "Production"


def notes(run: dict[str, Any]) -> list[str]:
    """What else there is to say about a pull request run, a sentence each."""
    if "id" not in run:
        return []
    out: list[str] = []
    if run["reused"]:
        out.append(f"Not run again: nothing it runs with has changed since run #{run['check_run_number']}.")
    if run["error"]:
        out.append(run["error"])
    production = run["production"]
    if run["status"] not in PASSED:
        if run["external"]:
            article = "an" if run["external"].startswith("a") else "a"
            out.append(f"This looks like {article} {run['external']}, which may not come from the change.")
        if production:
            out.append(
                f"{beside(run)}'s latest run of it succeeded."
                if production["status"] == "succeeded"
                else f"{beside(run)}'s latest run of it failed too."
            )
    size = _size_words(run)
    if production and "lines" in production:
        size += f". {beside(run)}'s last successful run: {_size_words(production)}"
    out.append(size + ".")
    if run["status"] == "succeeded" and not run["known"]:
        out.append("Duckbuild couldn't tell which tables it wrote.")
    if run["no_rows"]:
        out.append(f"Got no rows, so left out of a build: {_list(run['no_rows'])}.")
    for build in run["builds"]:
        what = "everything it builds" if build["sources"] is None else _list(build["sources"]) or "nothing"
        out.append(f"{build['job']} would build {'from ' if build['sources'] else ''}{what}.")
    return out
