from conducktor import runs
from conducktor.web import results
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


def test_what_needs_attention_is_open_and_the_bulk_is_closed():
    nodes = [*many(60, "test", "pass"), *many(10, "model", "success"), node("test.shop.w.aaaaaaaaaa", "warn")]
    buckets = {b.key: b for b in results.group(nodes)}
    assert buckets["warned"].open and not buckets["passed"].open
    passed = {t.type: t for t in buckets["passed"].types}
    assert [t.type for t in buckets["passed"].types] == ["model", "test"]  # Models before tests.
    assert passed["model"].open and not passed["test"].open


def test_a_small_run_shows_everything():
    buckets = results.group([*many(5, "test", "pass"), *many(3, "model", "success")])
    assert all(b.open and all(t.open for t in b.types) for b in buckets)


def test_unknown_statuses_are_kept_not_dropped():
    buckets = results.group([node("model.shop.a", "partial success")])
    assert [(b.key, b.open, b.show_status) for b in buckets] == [("other", True, True)]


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
    page = browser.get(f"/runs/{run_id}").text
    assert '<details class="result-group result-group-failed" open>' in page
    assert '<details class="result-group result-group-passed">' in page  # Collapsed: 45 passing results.
    assert "Binder Error &lt;x&gt;" in page and 'title="model.shop.broken"' in page
    assert '<span class="result-total">46</span>' in page


def test_notes_drop_a_message_that_only_repeats_the_status():
    base = {"message": "Warn", "failures": 2}
    assert results.note(base) == "2 failing"
    assert results.note({"message": "Got 14 results", "failures": 14}) == "Got 14 results (14 failing)"
    assert results.note({"message": "pass", "failures": None}) == ""
    assert results.note({"message": "Binder Error", "failures": None}) == "Binder Error"
