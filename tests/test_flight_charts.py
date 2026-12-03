"""A flight run's workflow: reading its chart and log, laying them out, and following a run that's going."""

from datetime import UTC, datetime

from duckbuild import flight_charts, flights
from duckbuild.worker import flight_live
from tests.test_api import agent, call, make_token
from tests.test_flights import FakeAccount, deploy, flights_env, follow, write_flight

CHART = """flowchart TD
  attach[Attach MySQL and ensure flight_tracker]:::extract --> list[List MySQL base tables]:::extract
  list --> pick[Pick tables to examine]:::extract --> route{Incremental or full?}:::switch
  route -->|incremental| merge[Merge changed rows by key]:::load
  route -->|full| replace[Replace table in full]:::load
  merge --> verify{Row counts match the source?}:::check
  replace --> verify
  verify -->|drift| repair[Repair drifted table with a full refresh]:::load
  verify -->|match| write[Write flight_tracker rows]:::load
  repair --> write
  class merge,replace,repair fanout
"""


def ts(seconds: float) -> str:
    return f"ts=2026-12-03T10:00:{seconds:06.3f}+00:00"


LOG = "\n".join(
    [
        f"@flight-run attach running {ts(0)}",
        f"@flight-run attach ok effect=net:source-mysql {ts(2.8)}",
        f"@flight-run list running {ts(2.8)}",
        f"@flight-run list ok effect=net:source-mysql {ts(2.974)}",
        f"@flight-run pick running {ts(3)}",
        f"@flight-run pick ok {ts(3.3)}",
        f"@flight-run route running key=a {ts(3.3)}",
        f"@flight-run route ok key=a branch=incremental {ts(4)}",
        f"@flight-run route running key=b {ts(3.3)}",
        f"@flight-run route ok key=b branch=full {ts(11)}",
        f"@flight-run merge running key=a {ts(11)}",
        f"@flight-run merge ok key=a rows=12 effect=table:raw.a {ts(12)}",
        f"@flight-run merge running key=c {ts(11)}",
        f'@flight-run merge failed key=c error="lock timeout" effect=table:raw.c {ts(11.5)}',
        f"@flight-run replace running key=b {ts(4)}",
        f"@flight-run replace ok key=b rows=1240 effect=table:raw.b {ts(11)}",
        f"@flight-run verify running {ts(12)}",
        f"@flight-run verify ok branch=match {ts(12.03)}",
        f"@flight-run write running {ts(12.1)}",
    ]
)


def test_parsing_charts():
    chart = flight_charts.parse(CHART)
    assert chart and len(chart.nodes) == 9 and chart.branches
    assert chart.nodes["route"].decision and chart.nodes["merge"].classes == {"load", "fanout"}
    assert ("route", "full", "") not in chart.edges and ("route", "replace", "full") in chart.edges
    odd = 'graph LR;\n a1["Pull; [x] --> y"] -.-> b-2 & c; %% note\n c -- later --> d((Done))\n %% all note'
    found = flight_charts.parse(odd)
    assert found and {n.id: n.label for n in found.nodes.values()} == {
        "a1": "Pull; [x] --> y",
        "b-2": "b-2",
        "c": "c",
        "d": "Done",
    }
    assert found.edges == [("a1", "b-2", ""), ("a1", "c", ""), ("c", "d", "later")]
    for bad in ("", None, "flowchart TD\n a[open --> b", "flowchart TD\n a ??? b"):
        assert flight_charts.parse(bad) is None


def test_the_view_of_a_finished_run():
    view = flight_charts.view(CHART, LOG, finished=True)
    rows = {r["id"]: r for r in view["rows"]}
    assert list(rows) == [
        "attach",
        "list",
        "pick",
        "route",
        "merge",
        "replace",
        "verify",
        "repair",
        "write",
    ]
    assert rows["attach"]["took"] == "2.8s" and rows["list"]["took"] == "174ms"
    assert rows["merge"]["status"] == "failed" and rows["merge"]["progress"] == "2 / 2"
    assert rows["merge"]["effects"][0]["text"] == "2 tables"
    assert rows["replace"]["effects"][0]["text"] == "raw.b" and rows["replace"]["progress"] == "1 / 1"
    assert rows["replace"]["instances"][0]["progress"] == "1,240 rows"
    assert rows["repair"]["status"] == "skipped" and rows["write"]["status"] == "stalled"
    # The side branch gets its own lane, left of the main one.
    assert rows["merge"]["x"] < rows["route"]["x"] == rows["replace"]["x"] == rows["verify"]["x"]
    into_repair = [link for link in rows["repair"]["links"] if link["arrow"]]
    assert [link["state"] for link in into_repair] == ["untaken"]
    assert [t["label"] for t in view["ticks"]] == ["0s", "5s", "10s"]


def test_the_view_of_a_run_thats_going():
    now = datetime(2026, 12, 3, 10, 0, 15, tzinfo=UTC)
    view = flight_charts.view(CHART, "\n".join(LOG.splitlines()[:3]), finished=False, now=now)
    rows = {r["id"]: r for r in view["rows"]}
    assert (rows["list"]["status"], rows["pick"]["status"]) == ("running", "waiting")
    assert rows["list"]["took"] == "12.2s"
    # Without a chart, the steps are as they were logged; without either there's nothing to draw.
    assert [r["id"] for r in flight_charts.view(None, LOG, finished=True)["rows"]][:2] == ["attach", "list"]
    assert flight_charts.view("", "plain output", finished=True) is None


def test_a_watched_run_updates_as_it_goes(app, admin, worker, sql, keys, repo):
    browser, _ = admin
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    (repo / "flights/orders/chart.mmd").write_text("flowchart TD\n  load[Load the orders] --> done\n")
    from tests.conftest import git

    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "chart")
    deploy(worker, sql, env_id)
    number = account.add_run("orders", "RUNNING")
    flight_id = account.flights["orders"]
    account.log_data[(flight_id, number)] = ["@flight-run load running"]
    follow(worker)
    run = sql.execute("select * from flight_runs").fetchone()
    assert run["log"] is None

    reader = flight_live.Reader(worker)
    assert reader.once(sql) == 0  # Nobody's watching.
    where = sql.execute(
        "select p.slug, e.slug as env from environments e join projects p on p.id = e.project_id where e.id = %s",
        (env_id,),
    ).fetchone()
    url = f"/{where['slug']}/{where['env']}/flights/orders/runs/{run['id']}"
    page = browser.get(url).text
    assert "Load the orders" in page and "every 2s" in page
    assert reader.once(sql) == 1 and len(reader.open) == 1
    assert "mark-running" in browser.get(url).text

    account.finish("orders", number, "SUCCEEDED", exit_code=0, lines=["@flight-run load ok rows=3"])
    assert reader.once(sql) == 1
    page = browser.get(url).text
    assert "3 rows" in page and "every 2s" not in page
    assert reader.once(sql) == 0 and not reader.open
    assert call(agent(app, make_token(browser)), "get_flight_run", flight_run_id=run["id"]).json()["finished"]
    assert flights.events("x") == []
