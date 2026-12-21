"""The semantic layer against a small project's semantic manifest, with a local DuckDB file standing in for
MotherDuck. tests/shop is the project; its semantic_manifest.json came from dbt v2's parse."""

import base64
import json
import shutil
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import duckdb
import pytest
from nacl.public import PrivateKey, SealedBox

from duckbuild_semantic import guard
from duckbuild_semantic.server import make_handler
from duckbuild_semantic.service import Service, ServiceError, lock_down

SHOP = Path(__file__).parent / "shop"
RUN = 7

DATA = """
create schema marts;
create table marts.customers as select * from (values (1, 'US'), (2, 'CA'), (3, 'US'), (4, 'MX')) t(customer_id, region);
create table marts.orders as select * from (values
    (10, 1, date '2026-01-05', 20.0), (11, 2, date '2026-01-20', 35.0),
    (12, 1, date '2026-02-03', 15.0), (13, 3, date '2026-03-14', 50.0)
) t(order_id, customer_id, ordered_at, amount);
create table marts.dates as select cast(range as date) as date_day
    from range(date '2025-01-01', date '2027-01-01', interval 1 day);
create schema raw;
create table raw.secrets as select 'hunter2' as password;
"""


@pytest.fixture
def key() -> PrivateKey:
    return PrivateKey.generate()


def sealed(key: PrivateKey, token: str = "md-read-token") -> str:
    return base64.b64encode(SealedBox(key.public_key).encrypt(token.encode())).decode()


@pytest.fixture
def service(tmp_path, key) -> Service:
    runs = tmp_path / "artifacts" / "runs" / str(RUN)
    runs.mkdir(parents=True)
    shutil.copy(SHOP / "semantic_manifest.json", runs / "semantic_manifest.json")
    database = tmp_path / "shop.duckdb"
    with duckdb.connect(str(database)) as conn:
        conn.execute(DATA)
    tokens: list[str] = []

    def connect(token: str) -> duckdb.DuckDBPyConnection:
        tokens.append(token)
        conn = duckdb.connect(str(database), read_only=True)
        lock_down(conn)
        return conn

    svc = Service(tmp_path / "artifacts", base64.b64encode(bytes(key)).decode(), connect=connect)
    svc.tokens = tokens  # type: ignore[attr-defined]
    return svc


def test_metrics_are_listed_with_labels_and_domains(service):
    metrics = service.call("list_metrics", RUN, {}, None)["metrics"]
    assert [m["name"] for m in metrics] == ["average_order_value", "order_count", "revenue"]
    revenue = metrics[2]
    assert revenue == {
        "name": "revenue",
        "label": "Revenue",
        "description": "Total order amount.",
        "type": "simple",
        "domains": ["sales"],
    }
    # Both ways of tagging a domain count: meta.domain, and flags like domain_operations: true.
    assert metrics[1]["domains"] == ["operations"]
    assert [m["name"] for m in service.call("list_metrics", RUN, {"domain": "Sales"}, None)["metrics"]] == [
        "revenue"
    ]
    assert [
        m["name"] for m in service.call("list_metrics", RUN, {"search": "per order"}, None)["metrics"]
    ] == ["average_order_value"]


def test_metrics_come_a_page_at_a_time_with_the_fields_asked_for(service):
    first = service.call("list_metrics", RUN, {"limit": 2, "fields": ["label"]}, None)
    assert first == {
        "metrics": [
            {"name": "average_order_value", "label": "Average order value"},
            {"name": "order_count", "label": "Orders"},
        ],
        "total": 3,
        "next": "order_count",
    }
    last = service.call("list_metrics", RUN, {"limit": 2, "after": first["next"]}, None)
    assert [m["name"] for m in last["metrics"]] == ["revenue"] and last["next"] is None and last["total"] == 3
    for bad in ({"limit": 0}, {"limit": 501}, {"fields": ["sql"]}, {"after": 3}):
        with pytest.raises(ServiceError):
            service.call("list_metrics", RUN, bad, None)


def test_dimensions_and_entities_for_metrics(service):
    found = service.call("get_dimensions", RUN, {"metrics": ["revenue"]}, None)
    by_name = {d["name"]: d for d in found["dimensions"]}
    assert by_name["customer__region"]["type"] == "dimension"
    assert by_name["customer__region"]["label"] == "Region"
    assert by_name["metric_time"]["type"] == "time_dimension"
    assert by_name["metric_time"]["grains"][:3] == ["day", "week", "month"]
    entities = service.call("get_entities", RUN, {"metrics": ["revenue"]}, None)["entities"]
    assert {e["name"] for e in entities} == {"order", "customer"}

    with pytest.raises(ServiceError) as missing:
        service.call("get_dimensions", RUN, {"metrics": ["profit"]}, None)
    assert missing.value.kind == "not_found" and "no metric profit" in missing.value.message


def test_compiled_sql_reads_the_built_tables(service):
    sql = service.call(
        "get_metrics_compiled_sql",
        RUN,
        {"metrics": ["revenue"], "group_by": [{"name": "metric_time", "grain": "month"}], "limit": 10},
        None,
    )["sql"]
    assert '"shop"."marts"."orders"' in sql and "LIMIT 10" in sql and "--" not in sql
    assert not service.tokens  # Compiling never connects.


def test_a_query_runs_read_only_and_caps_its_rows(service, key):
    args = {
        "metrics": ["revenue", "order_count"],
        "group_by": ["customer__region", {"name": "metric_time", "grain": "month"}],
        "order_by": [{"name": "metric_time__month"}, "customer__region"],
        "where": "{{ Dimension('customer__region') }} = 'US'",
    }
    result = service.call("query_metrics", RUN, args, sealed(key))
    assert [c["name"] for c in result["columns"]] == [
        "customer__region",
        "metric_time__month",
        "revenue",
        "order_count",
    ]
    assert [r[1][:7] for r in result["rows"]] == ["2026-01", "2026-02", "2026-03"]
    assert [r[2] for r in result["rows"]] == [20.0, 15.0, 50.0]
    assert result["row_count"] == 3 and result["truncated"] is False
    assert service.tokens == ["md-read-token"]

    assert result["total_rows"] == 3 and result["offset"] == 0 and result["next_offset"] is None

    capped = service.call("query_metrics", RUN, args | {"limit": 2}, sealed(key))
    assert capped["row_count"] == 2 and capped["truncated"] is True and capped["next_offset"] == 2

    windowed = service.call(
        "query_metrics",
        RUN,
        {"metrics": ["revenue"], "start_time": "2026-02-01", "end_time": "2026-03-31"},
        sealed(key),
    )
    assert windowed["rows"] == [[65.0]]


def test_a_query_comes_a_page_at_a_time_in_a_stable_order(service, key):
    # Ordered by month alone, January's two regions tie; the group-bys break the tie the same way on every page.
    args = {
        "metrics": ["revenue"],
        "group_by": [{"name": "metric_time", "grain": "month"}, "customer__region"],
        "order_by": ["-metric_time__month"],
        "limit": 2,
    }
    first = service.call("query_metrics", RUN, args, sealed(key))
    assert [(r[0][:7], r[1]) for r in first["rows"]] == [("2026-03", "US"), ("2026-02", "US")]
    assert first["total_rows"] == 4 and first["next_offset"] == 2 and first["truncated"] is True
    last = service.call("query_metrics", RUN, args | {"offset": first["next_offset"]}, sealed(key))
    assert [(r[0][:7], r[1]) for r in last["rows"]] == [("2026-01", "CA"), ("2026-01", "US")]
    assert last["offset"] == 2 and last["next_offset"] is None and last["truncated"] is False
    assert [c["name"] for c in last["columns"]] == ["metric_time__month", "customer__region", "revenue"]

    # Past the end there's nothing, and no total to read.
    beyond = service.call("query_metrics", RUN, args | {"offset": 10}, sealed(key))
    assert beyond["rows"] == [] and beyond["total_rows"] is None and beyond["next_offset"] is None
    for bad in (-1, True, "2"):
        with pytest.raises(ServiceError):
            service.call("query_metrics", RUN, args | {"offset": bad}, sealed(key))


def test_saved_queries_are_listed_and_run_by_name(service, key):
    listed = service.call("list_saved_queries", RUN, {}, None)["saved_queries"]
    assert listed == [
        {
            "name": "revenue_by_region",
            "label": "Revenue by region",
            "description": "Revenue and orders for each customer region.",
            "metrics": ["revenue", "order_count"],
            "group_by": ["Dimension('customer__region')"],
            "where": ["{{ Dimension('customer__region') }} is not null"],
            "order_by": [],
            "limit": None,
        }
    ]
    assert service.call("list_saved_queries", RUN, {"search": "churn"}, None)["saved_queries"] == []
    assert not service.tokens  # Listing never connects.

    ran = service.call(
        "query_saved_query", RUN, {"name": "revenue_by_region", "order_by": ["customer__region"]}, sealed(key)
    )
    assert ran["saved_query"] == "revenue_by_region" and ran["metrics"] == ["revenue", "order_count"]
    assert [c["name"] for c in ran["columns"]] == ["customer__region", "revenue", "order_count"]
    assert ran["rows"] == [["CA", 35.0, 1], ["US", 85.0, 3]] and ran["truncated"] is False
    # A where narrows its own filter, and a limit caps it.
    us = service.call(
        "query_saved_query",
        RUN,
        {"name": "revenue_by_region", "where": "{{ Dimension('customer__region') }} = 'US'"},
        sealed(key),
    )
    assert us["rows"] == [["US", 85.0, 3]]
    capped = service.call("query_saved_query", RUN, {"name": "revenue_by_region", "limit": 1}, sealed(key))
    assert capped["row_count"] == 1 and capped["truncated"] is True and capped["total_rows"] == 2
    rest = service.call(
        "query_saved_query",
        RUN,
        {"name": "revenue_by_region", "limit": 1, "offset": capped["next_offset"]},
        sealed(key),
    )
    assert [capped["rows"][0][0], rest["rows"][0][0]] == ["CA", "US"] and rest["next_offset"] is None

    with pytest.raises(ServiceError) as missing:
        service.call("query_saved_query", RUN, {"name": "churn"}, sealed(key))
    assert missing.value.kind == "not_found" and "no saved query churn" in missing.value.message
    with pytest.raises(ServiceError) as refused:
        service.call(
            "query_saved_query",
            RUN,
            {"name": "revenue_by_region", "where": "length(read_text('/etc/hosts')) > 0"},
            sealed(key),
        )
    assert refused.value.kind == "forbidden"


def test_a_dimensions_values_with_or_without_metrics(service, key):
    found = service.call("get_dimension_values", RUN, {"dimension": "customer__region"}, sealed(key))
    assert found["values"] == ["CA", "MX", "US"] and found["truncated"] is False and found["metrics"] == []
    # With metrics, only the values they have data for: no orders came from MX.
    ordered = {"dimension": "customer__region", "metrics": ["revenue"]}
    assert service.call("get_dimension_values", RUN, ordered, sealed(key))["values"] == ["CA", "US"]
    # The search is matched as text, never run as SQL.
    for search, values in (("u", ["US"]), ("'; drop table x; --", [])):
        args = {"dimension": "customer__region", "search": search}
        assert service.call("get_dimension_values", RUN, args, sealed(key))["values"] == values
    capped = service.call(
        "get_dimension_values", RUN, {"dimension": "customer__region", "limit": 2}, sealed(key)
    )
    assert capped["values"] == ["CA", "MX"] and capped["truncated"] is True
    months = service.call(
        "get_dimension_values", RUN, {"dimension": "metric_time__month", "metrics": ["revenue"]}, sealed(key)
    )
    assert [v[:7] for v in months["values"]] == ["2026-01", "2026-02", "2026-03"]
    for bad in ({}, {"dimension": "customer__planet"}, {"dimension": "customer__region", "limit": 0}):
        with pytest.raises(ServiceError) as refused:
            service.call("get_dimension_values", RUN, bad, sealed(key))
        assert refused.value.kind == "invalid"


def test_a_filter_cant_reach_beyond_the_semantic_models(service, key):
    for where, said in (
        ("{{ Dimension('customer__region') }} in (select password from shop.raw.secrets)", "raw.secrets"),
        ("{{ Dimension('customer__region') }} in (select 1 from query_table('raw.secrets'))", "query_table"),
        ("{{ Dimension('customer__region') }} = getenv('HOME')", "getenv"),
        ("length(read_text('/etc/hosts')) > 0", "read_text"),
    ):
        with pytest.raises(ServiceError) as refused:
            service.call("query_metrics", RUN, {"metrics": ["revenue"], "where": where}, sealed(key))
        assert refused.value.kind == "forbidden" and said in refused.value.message, where
    assert not service.tokens  # Refused before connecting.


def test_the_session_itself_can_reach_no_files():
    conn = duckdb.connect()
    lock_down(conn)
    with pytest.raises(duckdb.Error):
        conn.execute("select * from read_text('/etc/hosts')")
    with pytest.raises(duckdb.Error):
        conn.execute("set enable_external_access = true")


def test_a_query_needs_a_token_sealed_to_this_service(service):
    with pytest.raises(ServiceError) as none:
        service.call("query_metrics", RUN, {"metrics": ["revenue"]}, None)
    assert none.value.kind == "unavailable" and "hasn't made a read-only token" in none.value.message
    with pytest.raises(ServiceError) as other:
        service.call("query_metrics", RUN, {"metrics": ["revenue"]}, sealed(PrivateKey.generate()))
    assert "sealed to another key" in other.value.message


def test_bad_queries_say_what_is_wrong(service, key):
    with pytest.raises(ServiceError) as bad:
        service.call(
            "query_metrics", RUN, {"metrics": ["revenue"], "group_by": ["customer__planet"]}, sealed(key)
        )
    assert bad.value.kind == "invalid" and "customer__region" in bad.value.message
    with pytest.raises(ServiceError) as grain:
        service.call(
            "query_metrics",
            RUN,
            {"metrics": ["revenue"], "group_by": [{"name": "metric_time", "grain": "eon"}]},
            None,
        )
    assert "grain should be one of" in grain.value.message
    with pytest.raises(ServiceError) as gone:
        service.call("list_metrics", 99, {}, None)
    assert gone.value.kind == "not_found"


def test_a_slow_query_is_stopped(service, key):
    service.timeout = 0.05
    original = service._run

    def slow(token, sql, cap, params=None):
        # A query that takes a while, through the same path and its timeout.
        return original(token, "select count(*) from range(10000000000)", cap)

    service._run = slow
    with pytest.raises(ServiceError) as stopped:
        service.call("query_metrics", RUN, {"metrics": ["revenue"]}, sealed(key))
    assert stopped.value.kind == "timeout"


def test_the_http_server_answers_in_json(service, key):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"

    def post(body):
        request = urllib.request.Request(
            f"{url}/v1/call", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        status, body = post({"op": "list_metrics", "run_id": RUN, "args": {}})
        assert status == 200 and len(body["result"]["metrics"]) == 3
        status, body = post(
            {"op": "query_metrics", "run_id": RUN, "args": {"metrics": ["revenue"]}, "token": sealed(key)}
        )
        assert status == 200 and body["result"]["rows"] == [[120.0]]
        status, body = post({"op": "get_dimensions", "run_id": RUN, "args": {"metrics": ["nope"]}})
        assert status == 404 and body["error"]["kind"] == "not_found"
        with urllib.request.urlopen(f"{url}/healthz") as response:
            assert json.load(response) == {"ok": True}
    finally:
        server.shutdown()


def test_allowed_relations_come_from_semantic_models_and_time_spines():
    manifest = json.loads((SHOP / "semantic_manifest.json").read_text())
    assert guard.allowed_relations(manifest) == {
        ("shop", "marts", "customers"),
        ("shop", "marts", "orders"),
        ("shop", "marts", "dates"),
    }
