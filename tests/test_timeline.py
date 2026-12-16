from datetime import UTC, datetime, timedelta

from duckbuild import runs
from duckbuild.web import timeline
from tests.test_worker import make_env, make_job

T0 = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)


def at(seconds):
    return T0 + timedelta(seconds=seconds)


def node(sql, run_id, unique_id, start, end, status="success", step=1):
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, started_at, finished_at)"
        " values (%s, %s, %s, %s, %s, %s, %s)",
        (run_id, step, unique_id, unique_id.split(".")[0], status, at(start), at(end)),
    )


def started(sql, run_id, unique_id, start, step=1):
    sql.execute(
        "insert into run_node_starts (run_id, step, unique_id, resource_type, started_at) values (%s, %s, %s, %s, %s)",
        (run_id, step, unique_id, unique_id.split(".")[0], at(start)),
    )


def test_timeline_has_finished_and_running_nodes(sql, keys):
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    assert timeline.build(sql, run_id, {}) is None  # Nothing has started.

    node(sql, run_id, "model.shop.orders", 0, 6)
    node(sql, run_id, "test.shop.not_null_orders_id.c1cebc1440", 6, 6.2, status="fail")
    started(sql, run_id, "model.shop.orders", 0)  # Finished since: its run_nodes row takes over.
    started(sql, run_id, "model.shop.customers", 1)
    sql.execute("update run_steps set status = 'running' where run_id = %s", (run_id,))

    t = timeline.build(sql, run_id, {1: "dbt build"})
    assert t["steps"] == [{"step": 1, "label": "dbt build"}]
    assert [(n["name"], n["type"], n["status"], n["end"] is None) for n in t["nodes"]] == [
        ("orders", "model", "success", False),
        ("customers", "model", "running", True),
        ("not_null_orders_id", "test", "fail", False),
    ]
    assert t["nodes"][0]["end"] - t["nodes"][0]["start"] == 6000

    # A step that ends with a node still going (killed, cancelled) ends that node with it.
    sql.execute(
        "update run_steps set status = 'cancelled', finished_at = %s where run_id = %s", (at(9), run_id)
    )
    customers = next(n for n in timeline.build(sql, run_id, {})["nodes"] if n["name"] == "customers")
    assert customers["status"] == "cancelled" and customers["end"] - customers["start"] == 8000


def test_run_page_shows_the_timeline(admin, sql, keys):
    browser, _ = admin
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    sql.execute("update runs set status = 'running', started_at = now() where id = %s", (run_id,))
    page = browser.get(f"/main/runs/{run_id}").text
    # Its own tab, saying so until a node starts.
    assert 'href="#timeline" data-tab="timeline"' in page and "Nothing has started yet." in page

    started(sql, run_id, "model.shop.orders", 0)
    poll = browser.get(f"/main/runs/{run_id}/log?after=0&results_seen=0").text
    assert 'id="run-timeline" hx-swap-oob="morph"' in poll and "model.shop.orders" in poll

    node(sql, run_id, "model.shop.orders", 0, 6)
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (run_id,))
    page = browser.get(f"/main/runs/{run_id}").text
    assert '<section class="panel timeline" id="run-timeline">' in page and "Model</li>" in page
    assert "Hide Tests" not in page  # Only when there are tests to hide.
    node(sql, run_id, "test.shop.not_null_orders_id.c1cebc1440", 6, 6.2, "warn")
    page = browser.get(f"/main/runs/{run_id}").text
    assert (
        'class="button button-small timeline-tests" data-morph="keep" aria-pressed="false"><i class="fa-solid fa-filter" aria-hidden="true"></i><span>Hide Tests</span>'
        in page
    )
    # Only a test warned, so the Warning key hides with the tests, as the Test key does.
    assert '<li class="timeline-test-key"><span class="key key-rect series-4"></span>Warning</li>' in page
    assert '<li class="timeline-test-key"><span class="key key-rect series-other"></span>Test</li>' in page


def test_a_step_narrowed_to_many_sources_is_labelled_short():
    from duckbuild import steps
    from duckbuild.web.routes_runs import _step_names

    many = ["build", "--select", "source:shop.orders+", "source:shop.customers+", "source:fx.rates+"]
    names = _step_names(
        [
            {"position": 1, "kind": steps.DBT, "args": many},
            {"position": 2, "kind": steps.DBT, "args": ["seed"]},
        ]
    )
    # As the Steps panel shows it, not every source in the tooltip.
    assert names == {1: "dbt build --select …", 2: "dbt seed"}
