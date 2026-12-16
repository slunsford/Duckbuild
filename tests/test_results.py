from duckbuild import runs
from duckbuild.web import results
from tests.test_worker import make_env, make_job


def node(unique_id, status, step=1, message=None):
    return {
        "step": step,
        "unique_id": unique_id,
        "resource_type": unique_id.split(".")[0],
        "status": status,
        "execution_time": 1.2,
        "message": message,
        "failures": None,
    }


def many(n, kind="test", status="pass"):
    return [node(f"{kind}.shop.{kind}_{i:03d}", status) for i in range(n)]


def test_short_names_drop_the_type_package_and_test_hash():
    assert results.short_name("model.shop.orders") == "orders"
    assert results.short_name("test.shop.not_null_orders_id.3c3ec4bee2") == "not_null_orders_id"
    assert results.short_name("model.shop.orders.v2") == "orders.v2"
    assert results.short_name("odd") == "odd"


def test_outcomes_come_in_order_and_empty_ones_are_left_out():
    nodes = [
        *many(40, "test", "pass"),
        *many(14, "model", "success"),
        node("test.shop.warned_one.aaaaaaaaaa", "warn"),
        node("model.shop.broken", "error", message="Binder Error"),
        node("test.shop.failed_one.bbbbbbbbbb", "fail"),
        node("model.shop.later", "skipped"),
    ]
    buckets = results.group(nodes)
    assert [(b.key, b.count) for b in buckets] == [
        ("failed", 2),
        ("warned", 1),
        ("passed", 54),
        ("skipped", 1),
    ]
    assert [b.summary for b in buckets] == ["1 model, 1 test", "test", "14 models, 40 tests", "model"]
    # Only a long section splits into type groups; a short one is a single table that names each row's type.
    assert [(b.key, b.nested, b.show_type) for b in buckets] == [
        ("failed", False, True),
        ("warned", False, False),
        ("passed", True, False),
        ("skipped", False, False),
    ]
    assert results.group([node("model.shop.a", "success")])[0].key == "passed"


def test_outcomes_start_closed_and_inside_the_bulk_of_tests_is_closed():
    nodes = [*many(60, "test", "pass"), *many(10, "model", "success"), node("test.shop.w.aaaaaaaaaa", "warn")]
    buckets = {b.key: b for b in results.group(nodes)}
    assert not any(b.open for b in buckets.values())
    passed = {t.type: t for t in buckets["passed"].types}
    assert [t.type for t in buckets["passed"].types] == ["model", "test"]  # Models before tests.
    assert passed["model"].open and not passed["test"].open


def test_a_small_run_opens_every_type():
    buckets = results.group([*many(5, "test", "pass"), *many(3, "model", "success")])
    assert all(not b.open and all(t.open for t in b.types) for b in buckets)


def test_unknown_statuses_are_kept_not_dropped():
    buckets = results.group([node("model.shop.a", "partial success")])
    assert [(b.key, b.open, b.show_status) for b in buckets] == [("other", False, True)]


def test_run_page_groups_results(app, admin, sql, keys):
    browser, _ = admin
    job = make_job(sql, make_env(sql, keys))
    run_id = runs.enqueue_job(sql, job, "manual")
    sql.execute("update runs set status = 'failed' where id = %s", (run_id,))
    rows = [
        *many(40, "test", "pass"),
        *many(5, "model", "success"),
        node("model.shop.broken", "error", message="Binder Error <x>"),
    ]
    for n in rows:
        sql.execute(
            "insert into run_nodes (run_id, step, unique_id, resource_type, status, execution_time, message)"
            " values (%s, %s, %s, %s, %s, %s, %s)",
            (
                run_id,
                n["step"],
                n["unique_id"],
                n["resource_type"],
                n["status"],
                n["execution_time"],
                n["message"],
            ),
        )
    page = browser.get(f"/main/runs/{run_id}").text
    assert '<details class="result-group result-group-failed" data-key="group:failed">' in page
    assert (
        '<details class="result-group result-group-passed" data-key="group:passed">' in page
    )  # Collapsed: 45 passing results.
    assert "Binder Error &lt;x&gt;" in page and 'title="model.shop.broken"' in page
    assert '<span class="result-total">46</span>' in page


def test_run_page_shows_progress_while_a_step_runs(app, admin, sql, keys):
    browser, _ = admin
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    sql.execute("update runs set status = 'running' where id = %s", (run_id,))
    sql.execute("update run_steps set status = 'running', node_total = 8 where run_id = %s", (run_id,))
    # dbt's total leaves out ephemeral models, which finish as no-ops.
    for n in [*many(3, "test", "pass"), node("model.shop.ephemeral", "no-op")]:
        sql.execute(
            "insert into run_nodes (run_id, step, unique_id, resource_type, status) values (%s, 1, %s, %s, %s)",
            (run_id, n["unique_id"], n["resource_type"], n["status"]),
        )
    page = browser.get(f"/main/runs/{run_id}").text
    assert '<span class="result-total">3/8</span>' in page
    assert 'aria-valuenow="3" aria-valuemin="0" aria-valuemax="8"><span style="width: 37.50%">' in page

    sql.execute("update run_steps set status = 'success' where run_id = %s", (run_id,))
    page = browser.get(f"/main/runs/{run_id}").text
    assert '<span class="result-total">4</span>' in page and "result-progress" not in page


def test_notes_drop_a_message_that_only_repeats_the_status():
    base = {"message": "Warn", "failures": 2}
    assert results.note(base) == "2 failing"
    assert results.note({"message": "Got 14 results", "failures": 14}) == "Got 14 results (14 failing)"
    assert results.note({"message": "pass", "failures": None}) == ""
    assert results.note({"message": "Binder Error", "failures": None}) == "Binder Error"


# Opening a result

WARNED_TEST = {
    "status": "warn",
    "message": "Warn",
    "failures": 2,
    "detail": {
        "file": "models/marts/flavors.yml",
        "sql": 'select flavor_categories\nfrom "coffee"."marts"."flavors"\nwhere flavor_categories is null',
        "test": {
            "kind": "not_null",
            "column": "flavor_categories",
            "on": "model.shop.flavors",
            "severity": "WARN",
            "warn_if": "!= 0",
            "error_if": "!= 0",
        },
        "timing": {"compile": 4.76, "execute": 4.76},
    },
}


def test_a_warning_is_explained_in_words():
    view = results.detail_view(WARNED_TEST)
    assert view["explanation"] == "2 rows in flavors have no value in flavor_categories."
    assert view["check"] == "not_null on flavor_categories of flavors"
    assert view["severity"] == "Warn. It warns when the number of failing rows is != 0."
    assert view["message"] is None and view["timing"] is None  # "Warn" echoes the status; one timing window.


def _explain(kind, count=3, **test):
    node = {
        "failures": count,
        "status": "fail",
        "detail": {"test": {"kind": kind, "on": "model.shop.orders", **test}},
    }
    return results.explain(node)


def test_each_kind_of_test_reads_naturally():
    assert _explain("not_null", 1, column="id") == "1 row in orders has no value in id."
    assert _explain("unique", column="id") == "id in orders has 3 values that appear more than once."
    assert _explain("accepted_values", column="size", values=["s", "m"]) == (
        "3 rows in orders have a size outside the accepted values (s, m)."
    )
    assert _explain("relationships", column="user_id", to="ref('users')", field="id") == (
        "3 rows in orders have a user_id with no match in users.id."
    )
    assert _explain("singular") == "The test's query returned 3 rows."
    assert _explain("unique_combination_of_columns", namespace="dbt_utils") == (
        "dbt_utils.unique_combination_of_columns on orders found 3 rows."
    )
    assert results.explain({"failures": 0, "status": "pass", "detail": {"test": {"kind": "unique"}}}) is None
    assert results.explain({"failures": None, "status": "error", "detail": {}}) is None


def test_a_failed_models_error_is_shown_whole():
    node = {
        "status": "error",
        "message": "Binder Error: no column amount",
        "failures": None,
        "detail": {"sql": "select 1"},
    }
    assert results.detail_view(node)["message"] == "Binder Error: no column amount"


def test_node_detail_keeps_the_facts_and_drops_the_noise():
    from duckbuild.worker import artifacts

    result = {
        "status": "warn",
        "compiled_code": "\n    \n\n\nselect 1\n\n\n    from t\n",
        "timing": [
            {
                "name": "execute",
                "started_at": "2026-11-17T13:48:58.5Z",
                "completed_at": "2026-11-17T13:49:03.5Z",
            }
        ],
        "adapter_response": {"rows_affected": 1},
    }
    node = {
        "resource_type": "test",
        "original_file_path": "models/x.yml",
        "column_name": "id",
        "attached_node": "model.shop.t",
        "test_metadata": {"name": "unique", "kwargs": {"column_name": "id"}},
        "config": {"severity": "WARN", "warn_if": "!= 0", "error_if": "!= 0", "where": None},
    }
    detail = artifacts.node_detail(result, node)
    assert detail["sql"] == "select 1\n\n    from t"  # Blank runs collapsed; the edges trimmed.
    assert detail["test"] == {
        "kind": "unique",
        "column": "id",
        "on": "model.shop.t",
        "severity": "WARN",
        "warn_if": "!= 0",
        "error_if": "!= 0",
    }
    assert detail["timing"] == {"execute": 5.0} and "rows" not in detail

    model = {
        "resource_type": "model",
        "original_file_path": "models/a.sql",
        "database": "shop",
        "schema": "main",
        "name": "a",
        "config": {"materialized": "table"},
        "depends_on": {"nodes": ["model.shop.b"]},
    }
    built = artifacts.node_detail(
        {
            "status": "success",
            "adapter_response": {"rows_affected": 42},
            "compiled_code": "select secret from t",
        },
        model,
    )
    # dbt's DuckDB adapter reports 0 for every model; the worker counts the table after the step instead.
    assert "rows" not in built and built["relation"] == "shop.main.a" and built["materialized"] == "table"
    assert (
        "sql" not in built
    )  # A passing model's SQL is in the repo; only tests and non-passing results keep theirs.

    failed = {"status": "error", "adapter_response": {"rows_affected": 0}, "compiled_code": "select bad"}
    broken = artifacts.node_detail(failed, model)
    assert broken["sql"] == "select bad"


def test_opening_a_result_loads_its_detail(app, admin, sql, keys):
    import json

    browser, _ = admin
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, failures, message, detail)"
        " values (%s, 1, 'test.shop.not_null_flavors_flavor_categories.893bc46fa0', 'test', 'warn', 2, 'Warn', %s)",
        (run_id, json.dumps(WARNED_TEST["detail"])),
    )
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, message)"
        " values (%s, 1, 'model.shop.old', 'model', 'success', null)",
        (run_id,),
    )
    page = browser.get(f"/main/runs/{run_id}").text
    assert f'hx-get="/main/runs/{run_id}/results/detail?step=1&amp;node=model.shop.old"' in page
    assert 'hx-trigger="toggle from:closest details once"' in page

    node = "test.shop.not_null_flavors_flavor_categories.893bc46fa0"
    html = browser.get(f"/main/runs/{run_id}/results/detail", params={"step": 1, "node": node}).text
    assert "2 rows in flavors have no value in flavor_categories." in html
    assert "models/marts/flavors.yml" in html and "where flavor_categories is null" in html
    # A result from before details were kept still opens, and says so.
    old = browser.get(f"/main/runs/{run_id}/results/detail", params={"step": 1, "node": "model.shop.old"}).text
    assert "Details weren't kept for this result." in old
    assert (
        browser.get(
            f"/main/runs/{run_id}/results/detail", params={"step": 1, "node": "model.shop.nope"}
        ).status_code
        == 404
    )


def test_the_sql_block_has_a_copy_button(app, admin, sql, keys):
    import json

    browser, _ = admin
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys)), "manual")
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, detail)"
        " values (%s, 1, 'model.shop.a', 'model', 'error', %s)",
        (run_id, json.dumps({"sql": "select 1"})),
    )
    params = {"step": 1, "node": "model.shop.a"}
    html = browser.get(f"/main/runs/{run_id}/results/detail", params=params).text
    assert "data-copy-scope" in html and 'data-copy-target="pre"' in html
    assert (
        'class="icon-button"' in html and 'aria-label="Copy SQL"' in html and ">Copy<" not in html
    )  # Icon only.
    assert (
        "/static/js/copy.js?v=" in browser.get("/").text
    )  # Loaded on every page; the fragment arrives by htmx.
    # No SQL, no button.
    sql.execute("update run_nodes set detail = '{}'::jsonb where run_id = %s", (run_id,))
    assert "data-copy-target" not in browser.get(f"/main/runs/{run_id}/results/detail", params=params).text


def test_a_result_in_two_steps_says_which_by_its_command():
    nodes = [
        node("model.shop.orders", "success", step=1),
        node("model.shop.orders", "success", step=2),
        node("model.shop.once", "success", step=2),
    ]
    commands = {1: "seed", 2: "build --select tag:daily"}
    rows = {(r["unique_id"], r["step"]): r for b in results.group(nodes, commands) for r in b.rows}
    assert (
        rows[("model.shop.orders", 1)]["repeated"]
        and rows[("model.shop.orders", 1)]["step_command"] == "seed"
    )
    assert rows[("model.shop.orders", 2)]["step_command"] == "build --select tag:daily"
    assert not rows[("model.shop.once", 2)]["repeated"]  # Appears once: nothing to tell apart.


def test_the_opened_row_names_its_step_by_command_only_when_there_are_several(app, admin, sql, keys):
    browser, _ = admin
    env = make_env(sql, keys)
    for name, steps in (("Single", ["build"]), ("Multi", ["seed", "build --select tag:daily"])):
        run_id = runs.enqueue_job(sql, make_job(sql, env, name=name, steps=steps), "manual")
        sql.execute(
            "insert into run_nodes (run_id, step, unique_id, resource_type, status, detail)"
            " values (%s, %s, 'model.shop.a', 'model', 'success', '{}')",
            (run_id, len(steps)),
        )
        html = browser.get(
            f"/main/runs/{run_id}/results/detail", params={"step": len(steps), "node": "model.shop.a"}
        ).text
        if name == "Single":
            assert "<dt>Step</dt>" not in html
        else:
            assert "<dt>Step</dt><dd><code>dbt build --select tag:daily</code></dd>" in html
            assert "of 2" not in html  # The command, not a number.


def test_the_log_can_be_copied_or_downloaded(app, admin, sql, keys):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    run_id = runs.enqueue_job(sql, make_job(sql, make_env(sql, keys), name="Deploy Prod!"), "manual")
    lines = [
        "Step 1 of 1",
        "\x1b[32m\x1b[1m Passed\x1b[0m test  not_null_orders_id [1 of 2]",
        "Finished <ok> & done",
    ]
    for seq, line in enumerate(lines, start=1):
        sql.execute("insert into run_logs (run_id, seq, line) values (%s, %s, %s)", (run_id, seq, line))

    page = browser.get(f"/main/runs/{run_id}").text
    assert 'aria-label="Copy Log"' in page and f'href="/main/runs/{run_id}/log.txt" download' in page
    assert 'aria-label="Download Log"' in page

    download = browser.get(f"/main/runs/{run_id}/log.txt")
    assert download.status_code == 200 and download.headers["content-type"].startswith("text/plain")
    assert download.headers["content-disposition"] == f'attachment; filename="Deploy-Prod-run-{run_id}.log"'
    # In order, one line each, no color codes, and the text exactly as logged (nothing escaped for HTML).
    assert download.text == "Step 1 of 1\n Passed test  not_null_orders_id [1 of 2]\nFinished <ok> & done\n"
    assert download.headers["x-content-type-options"] == "nosniff"

    assert browser.get("/main/runs/999999/log.txt").status_code == 404
    # Logs are for the people who build the data, not viewers.
    assert make_viewer(app, browser, "operator").get(f"/main/runs/{run_id}/log.txt").status_code == 200
    assert make_viewer(app, browser).get(f"/main/runs/{run_id}/log.txt").status_code == 403
