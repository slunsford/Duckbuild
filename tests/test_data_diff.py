"""The data diff: which models a pull request run compares, how, and where the report shows up."""

import json
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from duckbuild import diffs, runs
from duckbuild.worker import artifacts
from duckbuild.worker import diff as data_diff
from tests import test_ci
from tests.test_api import agent, call, make_token
from tests.test_ci import branch, ci_job, deliver, pull_request
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer
from tests.test_worker import log_text, make_job, run_row

# The CI tests' fixtures: a fake GitHub, and an instance connected to it.
pem, hub, github_setup = test_ci.pem, test_ci.hub, test_ci.github_setup


def model(name, database, schema="main", materialized="table", **extra):
    return {
        "resource_type": "model",
        "name": name,
        "alias": name,
        "database": database,
        "schema": schema,
        "config": {"materialized": materialized, **extra.pop("config", {})},
        **extra,
    }


def column_test(kind, column, on="model.analytics.orders", where=None):
    return {
        "resource_type": "test",
        "attached_node": on,
        "column_name": column,
        "config": {"where": where},
        "test_metadata": {"name": kind, "kwargs": {"column_name": column}},
    }


# Finding the key


def test_the_key_comes_from_constraints_then_tests_then_config():
    def key(**node):
        nodes = {"model.analytics.orders": model("orders", "db", **node.pop("model", {})), **node}
        keys = data_diff.primary_keys({"nodes": nodes}, "model.analytics.orders")
        return keys[0] if keys else None

    assert key() is None
    assert key(model={"constraints": [{"type": "primary_key", "columns": ["id", "day"]}]}) == (
        ["id", "day"],
        "primary key constraint",
    )
    assert key(model={"columns": {"id": {"name": "id", "constraints": [{"type": "primary_key"}]}}}) == (
        ["id"],
        "primary key constraint",
    )
    tested = {
        "test.u_code": column_test("unique", "code"),
        "test.u_id": column_test("unique", "id"),
        "test.nn_id": column_test("not_null", "id"),
        "test.other": column_test("unique", "sku", on="model.analytics.items"),
    }
    # A column that's both unique and not null beats one that's only unique.
    assert key(**tested) == (["id"], "unique and not_null tests")
    assert key(**{"test.u_code": tested["test.u_code"]}) == (["code"], "unique test")
    combo = {
        "resource_type": "test",
        "attached_node": "model.analytics.orders",
        "test_metadata": {
            "name": "unique_combination_of_columns",
            "kwargs": {"combination_of_columns": ["store", "day"]},
        },
    }
    assert key(**{"test.combo": combo}) == (["store", "day"], "unique_combination_of_columns test")
    assert key(**{"test.combo": {**combo, "config": {"where": "not is_cancelled"}}}) is None
    assert key(model={"config": {"unique_key": "order_id"}}) == (["order_id"], "unique_key config")


def test_a_test_with_a_where_does_not_make_a_key():
    nodes = {
        "model.analytics.orders": model("orders", "db"),
        "test.u_house": column_test("unique", "house_sk", where="not is_cancelled"),
        "test.nn_house": column_test("not_null", "house_sk"),
        "test.u_sale": column_test("unique", "sale_sk"),
        "test.nn_sale": column_test("not_null", "sale_sk"),
    }
    assert data_diff.primary_keys({"nodes": nodes}, "model.analytics.orders") == [
        (["sale_sk"], "unique and not_null tests")
    ]


def test_every_possible_key_is_listed_once_in_order():
    nodes = {
        "model.analytics.orders": model("orders", "db", config={"unique_key": "id"}),
        "test.u_code": column_test("unique", "code"),
        "test.u_id": column_test("unique", "id"),
        "test.nn_id": column_test("not_null", "id"),
    }
    assert data_diff.primary_keys({"nodes": nodes}, "model.analytics.orders") == [
        (["id"], "unique and not_null tests"),
        (["code"], "unique test"),
    ]


# Choosing what to compare


def test_the_plan_compares_rebuilt_models_and_names_new_and_removed_ones():
    head = {
        "nodes": {
            "model.analytics.orders": model("orders", "analytics_pr_7"),
            "model.analytics.brand_new": model("brand_new", "analytics_pr_7"),
            "model.analytics.helper": model("helper", "analytics_pr_7", materialized="ephemeral"),
            # Deferred to, not rebuilt: its relation is the environment's own.
            "model.analytics.customers": model("customers", "analytics"),
            "test.analytics.u": column_test("unique", "id"),
            "test.analytics.nn": column_test("not_null", "id"),
        }
    }
    base = {
        "nodes": {
            "model.analytics.orders": model("orders", "analytics"),
            "model.analytics.helper": model("helper", "analytics", materialized="ephemeral"),
            "model.analytics.customers": model("customers", "analytics"),
            "model.analytics.legacy": model("legacy", "analytics"),
        }
    }
    built = [
        "model.analytics.orders",
        "model.analytics.brand_new",
        "model.analytics.helper",
        "model.analytics.customers",
        "test.analytics.u",
    ]
    compare, other = data_diff.plan(head, base, built)
    assert [(e["name"], e["base_relation"], e["head_relation"], e["primary_key"]) for e in compare] == [
        ("orders", ["analytics", "main", "orders"], ["analytics_pr_7", "main", "orders"], ["id"])
    ]
    assert sorted((e["name"], e["change"]) for e in other) == [("brand_new", "added"), ("legacy", "removed")]


def test_a_run_compares_at_most_so_many_models(monkeypatch):
    monkeypatch.setattr(data_diff, "MAX_MODELS", 2)
    names = ["a", "b", "c"]
    head = {"nodes": {f"model.x.{n}": model(n, "pr") for n in names}}
    base = {"nodes": {f"model.x.{n}": model(n, "prod") for n in names}}
    compare, other = data_diff.plan(head, base, [f"model.x.{n}" for n in names])
    assert [e["name"] for e in compare] == ["a", "b"]
    assert [(e["name"], e["change"]) for e in other] == [("c", "skipped")]
    assert "at most 2 models" in other[0]["note"]


# Comparing


@pytest.fixture
def duck():
    conn = duckdb.connect()
    conn.execute("attach ':memory:' as prod; attach ':memory:' as pr")
    yield conn
    conn.close()


def entry(name="orders", key=("id",)):
    return {
        "unique_id": f"model.analytics.{name}",
        "name": name,
        "base_relation": ["prod", "main", name],
        "head_relation": ["pr", "main", name],
        "primary_key": list(key) if key else None,
        "key_source": "unique and not_null tests" if key else None,
    }


def test_rows_are_matched_by_key_and_changes_counted_per_column(duck):
    duck.execute(
        "create table prod.orders as select range as id, range * 10 as amount, 'open' as state, 1 as gone"
        " from range(10)"
    )
    duck.execute(
        "create table pr.orders as select range as id,"
        " (case when range = 3 then 999 else range * 10 end)::bigint as amount,"
        " case when range in (3, 4) then 'closed' else 'open' end as state, 'x' as fresh from range(1, 12)"
    )
    [m] = data_diff.compare_all(duck, [entry()])
    assert (m["change"], m["base_rows"], m["head_rows"]) == ("compared", 10, 11)
    assert (m["added_rows"], m["removed_rows"], m["matched_rows"], m["changed_rows"]) == (2, 1, 9, 2)
    columns = {c["name"]: c for c in m["columns"]}
    assert columns["amount"]["changed"] == 1 and columns["state"]["changed"] == 2
    assert columns["id"]["changed"] is None
    assert (columns["fresh"]["base_type"], columns["gone"]["head_type"]) == (None, None)
    assert [r["id"] for r in m["samples"]["added"]] == [10, 11]
    assert [r["id"] for r in m["samples"]["removed"]] == [0]
    first = m["samples"]["changed"][0]
    assert first["key"] == {"id": 3}
    assert first["values"] == [
        {"column": "amount", "base": 30, "head": 999},
        {"column": "state", "base": "open", "head": "closed"},
    ]


def test_a_retyped_column_is_compared_as_text(duck):
    duck.execute("create table prod.orders as select range as id, range::integer as n from range(3)")
    duck.execute("create table pr.orders as select range as id, range::bigint as n from range(3)")
    [m] = data_diff.compare_all(duck, [entry()])
    assert m["changed_rows"] == 0
    stored = {**m, "base_relation": None, "head_relation": None}
    assert diffs.column_changes(stored) == ["n INTEGER → BIGINT"]
    assert diffs.differs(stored)


def test_without_a_key_whole_rows_are_compared(duck):
    duck.execute("create table prod.events as select * from (values (1, 'a'), (2, 'b'), (2, 'b')) t(n, s)")
    duck.execute("create table pr.events as select * from (values (1, 'a'), (2, 'b'), (3, 'c')) t(n, s)")
    [m] = data_diff.compare_all(duck, [entry("events", key=None)])
    # EXCEPT ALL keeps duplicates: one of the two (2, 'b') rows is gone.
    assert (m["added_rows"], m["removed_rows"], m.get("changed_rows")) == (1, 1, None)
    assert m["samples"]["added"] == [{"n": 3, "s": "c"}]


def test_a_key_that_is_not_unique_falls_back_to_whole_rows(duck):
    duck.execute("create table prod.orders as select 1 as id, range as n from range(2)")
    duck.execute("create table pr.orders as select 1 as id, range as n from range(2)")
    [m] = data_diff.compare_all(duck, [entry()])
    assert m["primary_key"] is None and "isn't unique" in m["note"]
    assert (m["added_rows"], m["removed_rows"]) == (0, 0)
    assert not diffs.differs({**m, "column_changes": []})


def test_a_key_that_does_not_work_gives_way_to_the_next(duck):
    duck.execute("create table prod.orders as select 1 as id, range as code, 'open' as state from range(3)")
    duck.execute("create table pr.orders as select 1 as id, range as code, 'closed' as state from range(3)")
    others = [(["gone"], "unique_key config"), (["code"], "unique test")]
    [m] = data_diff.compare_all(duck, [{**entry(), "other_keys": others}])
    assert (m["primary_key"], m["key_source"], m.get("note")) == (["code"], "unique test", None)
    assert (m["added_rows"], m["removed_rows"], m["changed_rows"]) == (0, 0, 3)

    [m] = data_diff.compare_all(duck, [{**entry(), "other_keys": others[:1]}])
    assert m["primary_key"] is None
    assert m["note"] == "id isn't unique, gone isn't in both, so whole rows were compared."


def timed(**extra):
    return {**entry(), "skip_time_columns": True, "days_between": (1, 1), **extra}


def test_columns_that_change_with_time_alone_are_skipped(duck):
    select = (
        " as select range as id, range + {day} as days_since_order, greatest(5 - range - {day}, 0) as days_until_due,"
        " range + {day} as visits, timestamp '2026-01-01' + interval {day} day as synced_at,"
        " timestamp '2026-01-01' + interval {day} day as updated_at from range(10)"
    )
    duck.execute("create table prod.orders" + select.format(day=0))
    duck.execute("create table pr.orders" + select.format(day=1))
    [m] = data_diff.compare_all(duck, [timed()])
    columns = {c["name"]: c for c in m["columns"]}
    assert {n: c["skipped"] for n, c in columns.items() if c["skipped"]} == {
        "days_since_order": "+1 day",
        "days_until_due": "-1 day",
        "synced_at": "later",
    }
    # A count that isn't of days and a business timestamp are still compared.
    assert columns["visits"]["changed"] == columns["updated_at"]["changed"] == 10
    shown = {"base_relation": None, "head_relation": None, **m}
    assert {c["name"] for c in diffs.changed_columns(shown)} == {"visits", "updated_at"}

    [off] = data_diff.compare_all(duck, [entry()])
    assert not any(c["skipped"] for c in off["columns"])
    # Moved by a day, but the builds are further apart than that: the model changed.
    [other] = data_diff.compare_all(duck, [timed(days_between=(3, 4))])
    assert [c["name"] for c in other["columns"] if c["skipped"]] == ["synced_at"]


def test_a_day_count_that_changed_unevenly_or_a_timestamp_that_went_back_is_compared(duck):
    duck.execute(
        "create table prod.orders as select range as id, 5 as days_open, now() as synced_at from range(4)"
    )
    duck.execute(
        "create table pr.orders as select range as id, case when id = 2 then 60 else 6 end as days_open,"
        " now() - interval 1 day as synced_at from range(4)"
    )
    [m] = data_diff.compare_all(duck, [timed()])
    assert not any(c["skipped"] for c in m["columns"]) and m["changed_rows"] == 4


def test_without_a_key_metadata_timestamps_are_skipped(duck):
    duck.execute("create table prod.events as select 1 as n, timestamp '2026-01-01' as _loaded_at")
    duck.execute("create table pr.events as select 1 as n, timestamp '2026-01-02' as _loaded_at")
    [m] = data_diff.compare_all(duck, [{**entry("events", key=None), "skip_time_columns": True}])
    assert (m["added_rows"], m["removed_rows"]) == (0, 0)


def test_which_names_read_as_day_counts_and_metadata():
    assert all(map(data_diff.is_day_count, ["days_since_order", "daysUntilDue", "ACCOUNT_AGE", "tenure"]))
    assert not any(map(data_diff.is_day_count, ["orders_last_7_days", "average", "day_of_week", "amount"]))
    assert all(
        map(data_diff.is_metadata_time, ["synced_at", "_fivetran_synced", "dbt_loaded_at", "_updated_at"])
    )
    assert not any(map(data_diff.is_metadata_time, ["updated_at", "created_at", "sold_at", "dbt_valid_from"]))


def test_the_days_between_two_builds_cover_any_time_zone():
    def ran(day, hour):
        start = datetime(2026, 1, day, hour, tzinfo=UTC)
        return start, start + timedelta(minutes=20)

    assert data_diff.days_between(ran(1, 6), ran(1, 15)) == (1, 1)
    assert data_diff.days_between(ran(1, 6), ran(2, 15)) == (1, 2)
    assert data_diff.days_between(ran(1, 6), ran(4, 5)) == (2, 3)


def test_a_model_that_fails_does_not_stop_the_others(duck):
    duck.execute("create table prod.orders as select 1 as id")
    duck.execute("create table pr.orders as select 1 as id")
    missing, ok = data_diff.compare_all(duck, [entry("missing"), entry()])
    assert missing["change"] == "error" and "pr.main.missing wasn't found" in missing["note"]
    assert ok["change"] == "compared"


def test_a_cancelled_run_stops_comparing():
    [m] = data_diff.compare_all(None, [entry()], should_stop=lambda: True)
    assert m["change"] == "skipped" and "cancelled" in m["note"]


def test_long_values_are_cut_short():
    assert data_diff.value("x" * 500).endswith("…") and len(data_diff.value("x" * 500)) == data_diff.MAX_VALUE
    assert data_diff.value(None) is None and data_diff.value(3) == 3


# A pull request run, end to end


HEAD_MANIFEST = {
    "nodes": {
        "model.analytics.orders": model("orders", "analytics_ci_pr_7"),
        "test.analytics.unique_orders_id": column_test("unique", "id"),
        "test.analytics.not_null_orders_id": column_test("not_null", "id"),
    }
}
BASE_MANIFEST = {
    "nodes": {
        "model.analytics.orders": model("orders", "analytics_ci"),
        "model.analytics.legacy": model("legacy", "analytics_ci"),
    }
}


def local_diff(token, entries, work_dir, should_stop, reads):
    """Stands in for MotherDuck: both databases in one local DuckDB."""
    conn = duckdb.connect()
    conn.execute("attach ':memory:' as analytics_ci; attach ':memory:' as analytics_ci_pr_7")
    conn.execute("create table analytics_ci.orders as select range as id, range * 10 as amount from range(5)")
    conn.execute(
        "create table analytics_ci_pr_7.orders as select range as id,"
        " (case when range = 2 then -1 else range * 10 end)::bigint as amount from range(6)"
    )
    return data_diff.compare_all(conn, entries, should_stop)


def deferred_ci_job(sql, keys, worker):
    env_id, job_id = ci_job(sql, keys)
    base_run = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    sql.execute("update runs set status = 'success' where id = %s", (base_run,))
    state = artifacts.run_artifacts_dir(worker.settings.artifacts_dir, base_run)
    state.mkdir(parents=True)
    (state / "manifest.json").write_text(json.dumps(BASE_MANIFEST))
    sql.execute("insert into environment_state (environment_id, run_id) values (%s, %s)", (env_id, base_run))
    return env_id, job_id, base_run


def test_a_pull_request_run_diffs_its_models_and_reports_them(
    app, admin, sql, keys, worker, hub, github_setup, repo
):
    _, _, base_run = deferred_ci_job(sql, keys, worker)
    worker.run_diff = local_diff
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    assert worker.run_once()

    run = sql.execute("select id from runs where pr_number = 7").fetchone()
    log = log_text(sql, run["id"])
    assert run_row(sql, run["id"])["status"] == "success", log
    assert f"Comparing 1 model with run {base_run}" in log
    assert "Data diff: 1 of 1 model changed, 1 removed" in log

    diff = diffs.load(sql, run["id"])
    assert diff["status"] == "compared" and diff["base_run_id"] == base_run
    orders, legacy = diff["models"]
    assert (orders["name"], orders["primary_key"], orders["key_source"]) == (
        "orders",
        ["id"],
        "unique and not_null tests",
    )
    assert (orders["base_rows"], orders["head_rows"], orders["added_rows"], orders["changed_rows"]) == (
        5,
        6,
        1,
        1,
    )
    assert (legacy["name"], legacy["change"]) == ("legacy", "removed")

    # The check run and the comment say what changed, and link to the full diff.
    finished = hub.to("/check-runs/", "PATCH")[-1]
    assert "**Data diff:** 1 of 1 model changed, 1 removed" in finished["output"]["summary"]
    assert f"/main/runs/{run['id']}#data-diff" in finished["output"]["summary"]
    [comment] = hub.to("/comments", "POST")
    body = comment["body"]
    assert "#### Data diff: PR build" in body
    assert "| `orders` | 5 → 6 (+1) | 1 | 0 | 1 |  |" in body
    assert "| `legacy` | Removed |" in body

    # The run page shows the same diff, samples included.
    browser, _ = admin
    page = browser.get(f"/main/runs/{run['id']}").text
    assert 'id="data-diff"' in page and 'id="diff-orders"' in page
    assert "Changed Rows" in page and "<td><del>20</del> <ins>-1</ins></td>" in page

    # So does the API, summary first and one model in full.
    client = agent(app, make_token(browser, scope="operate"))
    summary = call(client, "get_data_diff", run=run["id"]).json()
    assert summary["summary"] == "1 of 1 model changed, 1 removed" and summary["total"] == 2
    assert "samples" not in summary["models"][0]
    full = call(client, "get_data_diff", run=run["id"], model="orders").json()
    assert full["model"]["samples"]["changed"] == [
        {"key": {"id": 2}, "values": [{"column": "amount", "base": 20, "head": -1}]}
    ]
    report = call(client, "get_ci_report", pull_request=7).json()
    assert report["jobs"][0]["data_diff"] == "1 of 1 model changed, 1 removed"


def test_the_environments_build_is_dated_by_the_last_run_that_built_the_model(
    app, sql, keys, worker, hub, github_setup, repo
):
    _, job_id, base_run = deferred_ci_job(sql, keys, worker)
    # The run deferred to finished just now without building orders; an older one built it.
    older = runs.enqueue_job(sql, sql.execute("select job_id from runs").fetchone()["job_id"], "manual")
    for run_id, days in ((base_run, 0), (older, 3)):
        sql.execute(
            "update runs set status = 'success', started_at = now() - make_interval(days => %s, mins => 5),"
            " finished_at = now() - make_interval(days => %s) where id = %s",
            (days, days, run_id),
        )
    sql.execute(
        "insert into run_nodes (run_id, unique_id, resource_type, status)"
        " values (%s, 'model.analytics.orders', 'model', 'success')",
        (older,),
    )
    seen = []
    worker.run_diff = lambda token, entries, *a: seen.extend(entries) or []
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    assert [(e["skip_time_columns"], e["days_between"]) for e in seen] == [(True, (3, 4))]

    seen.clear()
    sql.execute("update jobs set diff_skip_time_columns = false where id = %s", (job_id,))
    deliver(app, pull_request("synchronize", branch(repo, "again", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    assert len(seen) == 1 and "skip_time_columns" not in seen[0]


def test_an_environment_with_no_build_gives_no_diff_to_make(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    called = []
    worker.run_diff = lambda *a: called.append(a) or []
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    run = sql.execute("select id from runs where pr_number = 7").fetchone()
    diff = diffs.load(sql, run["id"])
    assert (
        diff["status"] == "skipped"
        and "has no successful build to compare with" in diff["note"]
        and not called
    )
    assert run_row(sql, run["id"])["status"] == "success"


def test_a_diff_that_breaks_does_not_fail_the_run(app, sql, keys, worker, hub, github_setup, repo):
    deferred_ci_job(sql, keys, worker)

    def broken(*args):
        raise RuntimeError("boom")

    worker.run_diff = broken
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    run = sql.execute("select id from runs where pr_number = 7").fetchone()
    assert run_row(sql, run["id"])["status"] == "success"
    diff = diffs.load(sql, run["id"])
    assert diff["status"] == "error" and diff["note"] == "Internal error: RuntimeError"
    assert "No data diff: an internal error" in log_text(sql, run["id"])


def test_a_run_that_is_not_a_pull_request_has_no_diff(worker, sql, keys, repo):
    _, job_id = ci_job(sql, keys)
    run_id = runs.enqueue_job(sql, job_id, "manual")
    worker.run_diff = lambda *a: pytest.fail("only pull request runs are diffed")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success" and diffs.load(sql, run_id) is None


def test_viewers_and_read_tokens_do_not_see_data_diffs(
    app, admin, sql, keys, worker, hub, github_setup, repo
):
    deferred_ci_job(sql, keys, worker)
    worker.run_diff = local_diff
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    run = sql.execute("select id from runs where pr_number = 7").fetchone()
    browser, _ = admin

    # A pull request's run is dev work: viewers don't see it, let alone its diff.
    viewer = make_viewer(app, browser)
    assert viewer.get(f"/main/runs/{run['id']}").status_code == 404
    operator = make_viewer(app, browser, "operator")
    assert 'id="data-diff"' in operator.get(f"/main/runs/{run['id']}").text

    reader = agent(app, make_token(browser))
    assert call(reader, "get_data_diff", run=run["id"]).status_code == 403
    assert call(reader, "get_ci_report", pull_request=7).json()["jobs"][0]["data_diff"] is None
    operate = agent(app, make_token(browser, scope="operate"))
    assert call(operate, "get_data_diff", run=run["id"]).status_code == 200


# How many sample rows, and saving every differing row to MotherDuck


def test_a_job_keeps_as_many_sample_rows_as_it_says(duck):
    duck.execute("create table prod.orders as select range as id from range(3)")
    duck.execute("create table pr.orders as select range as id from range(30)")
    [some] = data_diff.compare_all(duck, [{**entry(), "sample_rows": 4}])
    assert some["added_rows"] == 27 and len(some["samples"]["added"]) == 4
    [none] = data_diff.compare_all(duck, [{**entry(), "sample_rows": 0}])
    assert none["added_rows"] == 27 and none["samples"] == {}


def test_the_ci_job_form_sets_the_sample_rows(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV | {"ref_kind": "branch", "ref_name": "main"})
    form = {
        "name": "PR build",
        "steps": ["build"],
        "enabled": "on",
        "on_pull_request": "on",
        "job_type": "ci",
    }
    assert browser.post("/prod/jobs", data={**form, "diff_samples": "101"}).status_code == 422
    browser.post("/prod/jobs", data={**form, "diff_samples": "0"})
    assert sql.execute("select diff_samples from jobs").fetchone()["diff_samples"] == 0


def test_the_ci_job_form_sets_whether_time_based_columns_are_skipped(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV | {"ref_kind": "branch", "ref_name": "main"})
    form = {
        "name": "PR build",
        "steps": ["build"],
        "enabled": "on",
        "on_pull_request": "on",
        "job_type": "ci",
    }
    browser.post("/prod/jobs", data={**form, "diff_skip_time_columns": "on"})
    job = sql.execute("select id, diff_skip_time_columns as skips from jobs").fetchone()
    assert job["skips"] is True
    saved = browser.post(f"/jobs/{job['id']}", data=form)
    assert saved.status_code == 200
    assert sql.execute("select diff_skip_time_columns as skips from jobs").fetchone()["skips"] is False


def stored_model(**overrides):
    return {
        "name": "orders",
        "base_relation": "prod.main.orders",
        "head_relation": "pr.main.orders",
        "primary_key": ["id"],
        "columns": [
            {"name": "id", "base_type": "BIGINT", "head_type": "BIGINT"},
            {"name": "amount", "base_type": "INTEGER", "head_type": "BIGINT"},
            {"name": "note", "base_type": "VARCHAR", "head_type": "VARCHAR"},
        ],
        **overrides,
    }


def test_saving_writes_every_differing_row_in_motherduck(duck):
    duck.execute(
        "create table prod.orders as select range as id, (range * 10)::integer as amount, 'a' as note from range(10)"
    )
    duck.execute(
        "create table pr.orders as select range as id, (case when range = 3 then -1 else range * 10 end)::bigint"
        " as amount, 'a' as note from range(1, 12)"
    )
    duck.execute("create schema pr.duckbuild_diff")
    lines = []
    made = data_diff.save(duck, [stored_model()], ["pr", "duckbuild_diff"], lines.append)
    assert made == ["orders__added", "orders__removed", "orders__changed"]
    table = "pr.duckbuild_diff"
    assert duck.execute(f"select id from {table}.orders__added order by id").fetchall() == [(10,), (11,)]
    assert duck.execute(f"select id from {table}.orders__removed").fetchall() == [(0,)]
    # A retyped column compares as text, so only the real change shows, with both values.
    assert duck.execute(
        f"select id, amount__before, amount__after from {table}.orders__changed"
    ).fetchall() == [(3, "30", "-1")]
    assert "Saved pr.duckbuild_diff.orders__added: 2 rows" in lines

    # Without a key, whole rows: what each side has that the other doesn't.
    made = data_diff.save(duck, [stored_model(primary_key=None)], ["pr", "duckbuild_diff"], lines.append)
    assert made == ["orders__added", "orders__removed"]
    assert duck.execute(f"select count(*) from {table}.orders__added").fetchone() == (3,)


def test_a_diff_saves_beside_the_pull_requests_build():
    assert data_diff.save_location("analytics_ci_pr_7", None, "analytics_ci") == [
        "analytics_ci_pr_7",
        "duckbuild_diff",
    ]
    # Schema mode: one more schema named for the pull request, which its cleanup claims.
    from duckbuild import ci

    location = data_diff.save_location(None, "ci_pr_7", "analytics_ci")
    assert location == ["analytics_ci", "ci_pr_7_diff"] and ci.owned_schemas([location[1]], 7) == [
        "ci_pr_7_diff"
    ]


def test_an_operator_saves_a_diff_through_the_queue(app, admin, sql, keys, worker, hub, github_setup, repo):
    deferred_ci_job(sql, keys, worker)
    worker.run_diff = local_diff
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    run = sql.execute("select id from runs where pr_number = 7").fetchone()["id"]
    browser, _ = admin
    viewer = make_viewer(app, browser)
    assert viewer.post(f"/main/runs/{run}/diff/save").status_code == 403

    operator = make_viewer(app, browser, "operator")
    assert "Save to MotherDuck" in operator.get(f"/main/runs/{run}").text
    saved = operator.post(f"/main/runs/{run}/diff/save", follow_redirects=False)
    save_run = int(saved.headers["location"].rsplit("/", 1)[1])
    # Asking again while it waits gives the same run.
    again = operator.post(f"/main/runs/{run}/diff/save", follow_redirects=False)
    assert again.headers["location"] == f"/main/runs/{save_run}"

    written = []

    def save(token, models, location, work_dir, log, reads):
        written.append((location, [m["name"] for m in models]))
        log("Saved analytics_ci_pr_7.duckbuild_diff.orders__added: 1 rows")
        return ["orders__added", "orders__changed"]

    worker.run_save = save
    assert worker.run_once()
    assert run_row(sql, save_run)["status"] == "success", log_text(sql, save_run)
    assert written == [(["analytics_ci_pr_7", "duckbuild_diff"], ["orders"])]
    page = operator.get(f"/main/runs/{run}").text
    assert "Saved to <code>analytics_ci_pr_7.duckbuild_diff</code>" in page
    assert "<code>orders__changed</code>" in page and "Save to MotherDuck" in page
    assert "Save Data Diff" in operator.get(f"/main/runs/{save_run}").text

    # A newer run of the job replaces the tables it compared, and a closed pull request has been cleaned up.
    sql.execute(
        "insert into runs (environment_id, project_id, job_id, trigger, kind, pr_number, status)"
        " select environment_id, project_id, job_id, 'ci', 'job', 7, 'success' from runs where id = %s",
        (run,),
    )
    assert "newer run" in operator.post(f"/main/runs/{run}/diff/save").text
    sql.execute("delete from runs where id > %s and kind = 'job'", (save_run,))
    sql.execute("update pull_requests set state = 'closed'")
    assert "closed" in operator.post(f"/main/runs/{run}/diff/save").text


def test_a_page_of_a_saved_table_comes_back_in_a_stable_order(duck):
    from duckbuild.worker import diff_queries as diff_query_work

    duck.execute("create schema pr.duckbuild_diff")
    duck.execute(
        "create table pr.duckbuild_diff.orders__added as select 12 - range as id, repeat('x', 900) as note"
        " from range(12)"
    )
    columns, rows, total = diff_query_work.page(duck, ["pr", "duckbuild_diff", "orders__added"], 5, 3)
    assert columns == ["id", "note"] and total == 12
    assert [r[0] for r in rows] == [6, 7, 8]
    assert rows[0][1].endswith("…"), "long values are cut short"


def test_query_data_diff_reads_the_saved_tables_through_the_worker(
    app, admin, sql, keys, worker, hub, github_setup, repo
):
    import threading

    from duckbuild.worker import diff_queries as diff_query_work

    deferred_ci_job(sql, keys, worker)
    worker.run_diff = local_diff
    deliver(app, pull_request("opened", branch(repo, "feature", manifest=HEAD_MANIFEST)))
    worker.process_webhooks()
    worker.run_once()
    run = sql.execute("select id from runs where pr_number = 7").fetchone()["id"]
    browser, _ = admin
    client = agent(app, make_token(browser, scope="operate"))

    unsaved = call(client, "query_data_diff", run=run, model="orders", kind="added")
    assert unsaved.status_code == 404 and "save_data_diff" in unsaved.json()["error"]["message"]
    assert call(client, "query_data_diff", run=run, model="orders", kind="sideways").status_code == 400
    reader = agent(app, make_token(browser, label="Reader", scope="read"))
    assert call(reader, "query_data_diff", run=run, model="orders", kind="added").status_code == 403

    browser.post(f"/main/runs/{run}/diff/save")
    worker.run_save = lambda token, models, location, work_dir, log, reads: [
        "orders__added",
        "orders__changed",
    ]
    assert worker.run_once()

    asked = []

    def read(token, relation, offset, limit, work_dir):
        asked.append((token, relation, offset, limit))
        return ["id", "amount"], [[5, 50]], 3

    worker.read_diff_page = read
    stop = threading.Event()
    thread = threading.Thread(target=diff_query_work.serve, args=(worker, stop), daemon=True)
    thread.start()
    try:
        got = call(
            client, "query_data_diff", run=run, model="orders", kind="added", offset=2, limit=1
        ).json()
        assert got["table"] == "analytics_ci_pr_7.duckbuild_diff.orders__added"
        assert got["columns"] == ["id", "amount"] and got["rows"] == [[5, 50]]
        assert got["total"] == 3 and got["next"] is None and got["key"] == ["id"]
        assert "rows" in got["untrusted"]["fields"]
        assert asked[0][1:] == (["analytics_ci_pr_7", "duckbuild_diff", "orders__added"], 2, 1)
        assert sql.execute("select count(*) as n from diff_queries").fetchone()["n"] == 0, (
            "read once, then gone"
        )

        missing = call(client, "query_data_diff", run=run, model="orders", kind="removed")
        assert missing.status_code == 404 and "no orders__removed" in missing.json()["error"]["message"]

        def broken(*args):
            from duckbuild.worker.errors import RunError

            raise RunError("Couldn't read the table: it's gone")

        worker.read_diff_page = broken
        failed = call(client, "query_data_diff", run=run, model="orders", kind="added")
        assert failed.status_code == 503 and "it's gone" in failed.json()["error"]["message"]
    finally:
        stop.set()
        thread.join(10)

    sql.execute("update pull_requests set state = 'closed'")
    closed = call(client, "query_data_diff", run=run, model="orders", kind="added")
    assert closed.status_code == 404 and "closed" in closed.json()["error"]["message"]
