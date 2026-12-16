from datetime import UTC, date, datetime, timedelta

from duckbuild import runs
from duckbuild.web import trends
from tests.test_worker import make_env, make_job

TODAY = date(2026, 11, 17)


def built(sql, run_id, model, seconds, status="success"):
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, execution_time)"
        " values (%s, 1, %s, 'model', %s, %s)",
        (run_id, f"model.analytics.{model}", status, seconds),
    )


def finished(sql, job_id, status, day_offset, seconds):
    run_id = runs.enqueue_job(sql, job_id, "manual")
    end = datetime.combine(TODAY - timedelta(days=day_offset), datetime.min.time(), UTC) + timedelta(hours=12)
    sql.execute(
        "update runs set status = %s, started_at = %s, finished_at = %s where id = %s",
        (status, end - timedelta(seconds=seconds), end, run_id),
    )
    return run_id


def project(sql):
    return sql.execute("select id from projects order by id limit 1").fetchone()["id"]


def test_trends(sql, keys):
    prod, staging = make_env(sql, keys), make_env(sql, keys, slug="staging")
    nightly, hourly = make_job(sql, prod), make_job(sql, prod, name="Hourly")
    other = make_job(sql, staging, name="Staging build")
    first = finished(sql, nightly, "success", 0, 600)
    second = finished(sql, nightly, "failed", 0, 120)
    built(sql, first, "orders", 40.0)
    built(sql, first, "customers", 0.4)
    built(sql, second, "orders", 20.0)
    built(sql, second, "customers", 9.0, status="error")  # A failed build says nothing of how long one takes.
    finished(sql, hourly, "success", 1, 60)
    finished(sql, hourly, "error", 2, 30)
    built(sql, finished(sql, other, "success", 1, 300), "orders", 5.0)
    finished(sql, other, "cancelled", 1, 999)  # Not counted.
    finished(sql, other, "success", 40, 300)  # Outside the range.

    t = trends.build(sql, 7, None, project(sql), today=TODAY)
    assert len(t["per_day"]) == 7 and t["per_day"][-1] == {"day": "2026-11-17", "success": 1, "failed": 1}
    assert t["totals"]["runs"] == 5 and t["totals"]["failed"] == 2 and t["totals"]["success_rate"] == 0.6
    assert t["totals"]["median"] == 120

    # By environment, colored by id order so a filter never repaints them.
    assert [(s["name"], s["slot"]) for s in t["run_time"]] == [("Prod", 1), ("Staging", 2)]
    assert t["run_time"][0]["values"][-1] == 360  # median of 600 and 120
    assert t["run_time_rows"][0]["day"] == "2026-11-17"

    assert [(f["label"], f["value"]) for f in t["failures"]] == [("Hourly · Prod", 1), ("Nightly · Prod", 1)]
    # Models by median time to build, each in its own environment; no docs site yet, so no link.
    assert [(m["label"], m["value"], m["p90"], m["runs"]) for m in t["slowest"]] == [
        ("orders · Prod", 30.0, 38.0, 2),
        ("orders · Staging", 5.0, 5.0, 1),
        ("customers · Prod", 0.4, 0.4, 1),
    ]
    assert t["slowest"][0]["url"] is None

    scoped = trends.build(sql, 7, "staging", project(sql), today=TODAY)
    assert scoped["run_time_by"] == "job" and [s["name"] for s in scoped["run_time"]] == ["Staging build"]
    assert scoped["totals"]["runs"] == 1 and scoped["failures"] == []
    assert [m["label"] for m in scoped["slowest"]] == ["orders"]
    sql.execute(
        "insert into docs_sites (environment_id, build) select id, 'b1' from environments where slug = 'staging'"
    )
    linked = trends.build(sql, 7, "staging", project(sql), today=TODAY, docs_prefix="/docs/")
    assert linked["slowest"][0]["url"] == "/docs/staging/models/orders/"


def test_run_time_tile_counts_dbt_unless_another_kind_is_picked(sql, keys):
    prod = make_env(sql, keys)
    guides = make_env(sql, keys, slug="guides", target_database=None, dbt_target=None)
    finished(sql, make_job(sql, prod), "success", 0, 600)
    publish = runs.enqueue(sql, environment_id=guides, steps=[{"kind": "publish_guides"}], trigger="git")
    end = datetime.combine(TODAY, datetime.min.time(), UTC) + timedelta(hours=12)
    sql.execute(
        "update runs set status = 'success', started_at = %s, finished_at = %s where id = %s",
        (end - timedelta(seconds=5), end, publish),
    )

    t = trends.build(sql, 7, None, project(sql), today=TODAY)
    assert t["totals"]["runs"] == 2 and t["totals"]["median"] == 600 and t["totals"]["p90"] == 600
    assert trends.build(sql, 7, "guides", project(sql), today=TODAY)["totals"]["median"] == 5


def test_duration_format():
    assert [trends.duration(s) for s in (None, 0.42, 6.58, 9.96, 38, 252, 3570, 3600, 3900, 5532)] == [
        "—",
        "0.4s",
        "6.6s",
        "10s",
        "38s",
        "4m",
        "1h",
        "1h",
        "1h 5m",
        "1h 32m",
    ]


def test_dashboard_renders_trends(app, admin, sql, keys):
    browser, _ = admin
    job = make_job(sql, make_env(sql, keys))
    # The page counts back from the real date, not the fixed one the other tests use.
    run_id = runs.enqueue_job(sql, job, "manual")
    sql.execute(
        "update runs set status = 'success', started_at = now() - interval '2 minutes', finished_at = now()"
        " where id = %s",
        (run_id,),
    )
    page = browser.get("/?range=7").text
    assert 'data-chart="stacked-days"' in page and "Show as a Table" in page
    assert browser.get("/?range=999").status_code == 200  # Unknown ranges fall back to 30 days.
