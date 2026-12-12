"""The semantic layer from the app's side: turning it on, the share it reads through, the worker keeping its token
and share ready, and the query tools. The MetricFlow service itself is tested in semantic/tests."""

import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nacl.public import PrivateKey, SealedBox

from duckbuild import reconcile, sealing, semantic
from duckbuild.worker import artifacts
from duckbuild.worker import semantic as semantic_work
from duckbuild.worker.errors import RunError
from tests.test_api import agent, call, fake_semantic, make_token, serve_semantic
from tests.test_environments import ENV
from tests.test_portable import export, upload
from tests.test_runs_web import make_viewer

SHOP = Path(__file__).parent.parent / "semantic" / "tests" / "shop" / "semantic_manifest.json"
PROJECT = {
    "name": "Main",
    "slug": "main",
    "repo_url": "https://example.com/a.git",
    "dbt_project_dir": ".",
    "pages_dir": "pages",
}


def add_reader(browser) -> int:
    browser.post(
        "/admin/connections",
        data={"name": "Semantic reader", "username": "semantic_sa", "token": "md_reader_token_wxyz"},
    )
    return 2


def turn_on(browser, connection: int | str = 1, tables: str = "all", environment: int | str = 1):
    return browser.post(
        "/admin/projects/main",
        data=PROJECT
        | {
            "semantic_environment_id": str(environment),
            "semantic_connection_id": str(connection),
            "semantic_tables": tables,
        },
        follow_redirects=False,
    )


def kept_share(sql):
    return sql.execute("select * from environment_shares where for_semantic order by id desc").fetchone()


def test_a_project_turns_its_semantic_layer_on_and_off(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    assert "Turn it on" in browser.get("/admin/projects/main").text
    assert "None: no semantic layer" in browser.get("/admin/projects/main/edit").text

    # An environment without a connection isn't enough.
    refused = turn_on(browser, connection="")
    assert refused.status_code == 422 and "Choose the connection queries run as" in refused.text

    # Its own connection reads its database directly, so there's no share.
    assert turn_on(browser).status_code == 303
    page = browser.get("/admin/projects/main").text
    assert "<code>analytics_prod</code> directly" in page and "The worker makes one within a minute" in page
    assert kept_share(sql) is None

    # Another connection reads through a share Duckbuild keeps.
    reader = add_reader(browser)
    assert turn_on(browser, reader, "semantic_models").status_code == 303
    share = kept_share(sql)
    assert share["name"] == "analytics_prod_semantic" and share["managed"] and share["removed_at"] is None
    assert (share["access"], share["visibility"], share["update_mode"]) == (
        "restricted",
        "hidden",
        "automatic",
    )
    page = browser.get("/admin/projects/main").text
    assert "Through the share <code>analytics_prod_semantic</code>" in page
    assert "Only the semantic models&#39; tables" in page
    assert "Kept for the Semantic Layer" in browser.get("/prod/settings/databases").text

    # Off again: the share waits for a person to confirm its drop.
    browser.post("/admin/projects/main", data=PROJECT | {"semantic_environment_id": ""})
    assert kept_share(sql)["removed_at"] is not None
    assert "Turn it on" in browser.get("/admin/projects/main").text
    changes = [
        r["detail"]
        for r in sql.execute(
            "select detail from audit_log where action = 'project.semantic_layer' order by id"
        )
    ]
    assert changes[0]["environment"] == {"from": None, "to": "Production"}
    assert changes[1]["connection"] == {"from": "Prod writer", "to": "Semantic reader"}
    assert changes[2]["environment"] == {"from": "Production", "to": None}


def test_reconcile_creates_and_grants_the_share_filtered(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    turn_on(browser, add_reader(browser))
    envs = reconcile.load_environments(sql, 1)
    observed = {"1": {"databases": ["analytics_prod"], "shares": []}}
    ops, _, _ = reconcile.plan(envs, observed, reconcile.claims(sql, [1]))
    statements = {o["action"]: o["statements"] for o in ops}
    assert statements["create_share"] == [
        'create share if not exists "analytics_prod_semantic" from "analytics_prod"'
        " (ACCESS RESTRICTED, VISIBILITY HIDDEN, UPDATE AUTOMATIC)"
    ]
    assert statements["grant"] == ['grant read on share "analytics_prod_semantic" to user "semantic_sa"']

    # Filtered, it's created with only the semantic models' tables, and the columns they read.
    sql.execute(
        "update environment_shares set include_pattern = %s, secure_views = %s where for_semantic",
        (["marts.orders", "marts.dates"], json.dumps({"marts.orders": ["order_id", "amount"]})),
    )
    ops, _, _ = reconcile.plan(reconcile.load_environments(sql, 1), observed, reconcile.claims(sql, [1]))
    create = next(o for o in ops if o["action"] == "create_share")["statements"][0]
    assert "INCLUDE_PATTERN 'marts.orders, marts.dates')" in create
    assert create.endswith(
        ' with secure view replaces "marts"."orders" as (select "order_id", "amount" from "marts"."orders")'
    )


def test_a_filtered_share_holds_the_semantic_models_tables_and_columns():
    manifest = json.loads(SHOP.read_text())
    pattern, columns, outside = semantic.wanted_filter(manifest, "shop")
    assert pattern == ["marts.customers", "marts.dates", "marts.orders"] and outside == []
    assert columns == {
        "marts.customers": {"customer_id", "region"},
        "marts.orders": {"order_id", "customer_id", "ordered_at", "amount"},
    }
    # A semantic model in another database can't be read through this one's share.
    pattern, _, outside = semantic.wanted_filter(manifest, "elsewhere")
    assert pattern == [] and outside == ["shop.marts.customers", "shop.marts.dates", "shop.marts.orders"]
    # Expressions count every column they read, and one that can't be parsed shares its table whole.
    model = manifest["semantic_models"][0]
    model["dimensions"].append({"name": "big", "expr": "case when amount > 10 then region end"})
    assert semantic.semantic_columns(manifest)[f"marts.{model['node_relation']['alias']}"] >= {
        "amount",
        "region",
    }
    model["dimensions"].append({"name": "broken", "expr": "case when ((("})
    assert semantic.semantic_columns(manifest)[f"marts.{model['node_relation']['alias']}"] is None


def test_the_worker_mints_read_only_tokens_only_the_semantic_service_can_open(admin, sql, worker):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    turn_on(browser)
    minted = []

    def mint(token):
        minted.append(token)
        return f"read_only_{len(minted)}", datetime.now(UTC) + timedelta(hours=24)

    worker.mint_read_token = mint
    # Without the semantic key there's nothing to seal to, and the project page says so.
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    assert minted == [] and "DUCKBUILD_SEMANTIC_PUBLIC_KEY" in browser.get("/admin/projects/main").text

    key = PrivateKey.generate()
    worker.settings = replace(
        worker.settings, semantic_public_key=base64.b64encode(bytes(key.public_key)).decode()
    )
    sql.execute("update semantic_tokens set error_at = now() - interval '1 hour'")
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
        semantic_work.refresh_tokens(worker, conn)  # Still good, so not minted again.
    # Minted from the connection's own token, and sealed so only the semantic service opens it.
    assert minted == ["md_secret_token_abcd"]
    row = sql.execute("select * from semantic_tokens").fetchone()
    assert SealedBox(key).decrypt(bytes(row["sealed"])).decode() == "read_only_1" and row["error"] is None
    assert "Read-only, until" in browser.get("/admin/projects/main").text

    # Rotating the connection's token mints a new one at once.
    browser.post(
        "/admin/connections/1",
        data={"name": "Prod writer", "username": "prod_sa", "token": "md_rotated_token_efgh"},
    )
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    assert minted[-1] == "md_rotated_token_efgh"

    # A refused mint waits to retry, but rotating the token again retries at once.
    def refuse(token):
        raise RunError("MotherDuck refused to make a read-only token for this connection.")

    sql.execute("delete from semantic_tokens")
    worker.mint_read_token = refuse
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    worker.mint_read_token = mint
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    assert minted[-1] == "md_rotated_token_efgh"
    browser.post(
        "/admin/connections/1",
        data={"name": "Prod writer", "username": "prod_sa", "token": "md_rotated_token_ijkl"},
    )
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    assert minted[-1] == "md_rotated_token_ijkl"
    assert sql.execute("select error from semantic_tokens").fetchone()["error"] is None
    # Turned off, the token is forgotten.
    browser.post("/admin/projects/main", data=PROJECT | {"semantic_environment_id": ""})
    with worker.connect() as conn:
        semantic_work.refresh_tokens(worker, conn)
    assert sql.execute("select count(*) as n from semantic_tokens").fetchone()["n"] == 0


def test_the_worker_filters_the_share_after_a_build_and_attaches_it(admin, sql, worker):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    turn_on(browser, add_reader(browser), "semantic_models")
    run_id = sql.execute(
        "insert into runs (environment_id, project_id, trigger, status)"
        " select id, project_id, 'manual', 'success' from environments where slug = 'prod' returning id"
    ).fetchone()["id"]
    sql.execute("insert into environment_state (environment_id, run_id) values (1, %s)", (run_id,))
    state = artifacts.run_artifacts_dir(worker.settings.artifacts_dir, run_id)
    state.mkdir(parents=True)
    # The shop project's manifest, as if it built into analytics_prod.
    manifest = json.loads(SHOP.read_text())
    for relation in [m["node_relation"] for m in manifest["semantic_models"]] + [
        t["node_relation"] for t in manifest["project_configuration"]["time_spines"]
    ]:
        relation["database"] = "analytics_prod"
    (state / "semantic_manifest.json").write_text(json.dumps(manifest))
    synced, attached = [], []

    def sync(token, share, database, pattern, columns, work_dir):
        synced.append((token, share, database, pattern, columns))
        return {
            "exists": True,
            "views": {"marts.orders": ["order_id", "customer_id", "ordered_at", "amount"]},
            "changed": ["Shared only marts.customers, marts.dates, marts.orders"],
            "problems": [],
        }

    worker.sync_semantic_share = sync
    worker.attach_semantic_share = lambda token, alias, share, url, work_dir: attached.append(
        (token, alias, share)
    )
    with worker.connect() as conn:
        semantic_work.check_shares(worker, conn)
        semantic_work.check_shares(worker, conn)  # Nothing new: not checked again.

    # The filter is set as the database's owner; the share is attached as the reader, under the database's name.
    assert len(synced) == 1
    token, share, database, pattern, columns = synced[0]
    assert (token, share, database) == ("md_secret_token_abcd", "analytics_prod_semantic", "analytics_prod")
    assert pattern == ["marts.customers", "marts.dates", "marts.orders"]
    assert columns["marts.customers"] == {"customer_id", "region"}
    assert attached == [("md_reader_token_wxyz", "analytics_prod", "analytics_prod_semantic")]
    # Recorded, so reconcile creates or replaces the share with the same filter.
    row = kept_share(sql)
    assert row["include_pattern"] == pattern and row["secure_views"] == {
        "marts.orders": ["order_id", "customer_id", "ordered_at", "amount"]
    }
    assert sql.execute("select actor_id from audit_log where action = 'semantic.share_filter'").fetchone()
    assert sql.execute("select problems from semantic_status").fetchone()["problems"] == []

    # A share MotherDuck hasn't made yet is reconcile's to create, and the project page says so.
    worker.sync_semantic_share = lambda *a: {"exists": False, "views": {}, "changed": [], "problems": []}
    sql.execute("update semantic_status set fingerprint = ''")
    with worker.connect() as conn:
        semantic_work.check_shares(worker, conn)
    assert "Apply the project&#39;s reconcile plan" in browser.get("/admin/projects/main").text


def test_the_query_tools(app, admin, sql, monkeypatch):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    run_id = sql.execute(
        "insert into runs (environment_id, project_id, trigger, status)"
        " select id, project_id, 'manual', 'success' from environments where slug = 'prod' returning id"
    ).fetchone()["id"]
    sent: list[dict] = []
    fake_semantic(monkeypatch, sent)
    query = agent(app, make_token(browser, "BI app", scope="", query=True))
    reader = agent(app, make_token(browser, "Reader"))

    # Off: nothing to query.
    off = call(query, "list_metrics")
    assert off.status_code == 404 and "Main has no semantic layer" in off.json()["error"]["message"]
    serve_semantic(sql, run_id)

    # Query is a branch of its own: a read token can't query, and a query token can't read.
    assert call(reader, "list_metrics").status_code == 403
    assert call(query, "list_projects").status_code == 403
    listed = call(query, "list_metrics")
    assert listed.status_code == 200, listed.text
    assert listed.json()["environment"] == "prod" and listed.json()["metrics"][0]["name"] == "revenue"
    assert listed.json()["untrusted"]["fields"] == ["metrics"]
    # Listing needs only the manifest; running SQL also sends the sealed read-only token.
    assert sent[-1] == {"op": "list_metrics", "run_id": run_id, "args": {}}
    ran = call(
        query, "query_metrics", metrics=["revenue"], group_by=[{"name": "metric_time", "grain": "month"}]
    )
    assert ran.status_code == 200 and ran.json()["rows"] == [[120.0]]
    assert sent[-1]["token"] == base64.b64encode(b"sealed").decode()
    assert sent[-1]["args"] == {
        "metrics": ["revenue"],
        "group_by": [{"name": "metric_time", "grain": "month"}],
    }
    wrong = call(query, "list_metrics", environment="staging")
    assert wrong.status_code == 400 and "serves prod, not staging" in wrong.json()["error"]["message"]

    # A failure says why, with what the worker found, and is logged like a success.
    def unavailable(url, body, timeout):
        return 503, json.dumps({"error": {"kind": "unavailable", "message": "No token yet."}}).encode()

    monkeypatch.setattr(semantic, "transport", unavailable)
    sql.execute("update semantic_tokens set error = 'MotherDuck refused (401).'")
    failed = call(query, "query_metrics", metrics=["revenue"])
    assert failed.status_code == 503 and "MotherDuck refused (401)." in failed.json()["error"]["message"]
    log = sql.execute("select tool, metrics, row_count, error from semantic_queries order by id").fetchall()
    assert (
        log
        == [
            {"tool": "query_metrics", "metrics": ["revenue"], "row_count": 1, "error": None},
            {"tool": "query_metrics", "metrics": ["revenue"], "row_count": None, "error": log[1]["error"]},
        ]
        and "No token yet" in log[1]["error"]
    )
    assert "BI app" in browser.get("/admin/projects/main").text

    # A dimension's values read data too, so they're sent the token and kept in the log, with the dimension.
    fake_semantic(monkeypatch, sent)
    values = call(query, "get_dimension_values", dimension="customer__region", metrics=["revenue"])
    assert values.status_code == 200 and values.json()["values"] == ["CA", "US"]
    assert values.json()["untrusted"]["fields"] == ["values"]
    assert sent[-1]["op"] == "get_dimension_values" and sent[-1]["token"]
    assert sent[-1]["args"] == {"dimension": "customer__region", "metrics": ["revenue"]}
    logged = sql.execute(
        "select tool, metrics, dimension, row_count from semantic_queries order by id desc limit 1"
    ).fetchone()
    assert logged == {
        "tool": "get_dimension_values",
        "metrics": ["revenue"],
        "dimension": "customer__region",
        "row_count": 2,
    }
    assert "Values of <code>customer__region</code>" in browser.get("/admin/projects/main").text
    # Over the JSON API, a list in the query string comes comma-separated or repeated.
    for given in ("metrics=revenue,orders", "metrics=revenue&metrics=orders"):
        query.get(f"/api/v1/projects/main/dimensions/customer__region/values?{given}")
        assert sent[-1]["args"] == {"dimension": "customer__region", "metrics": ["revenue", "orders"]}

    # A saved query runs by name, and is logged with the metrics it ran, which the call didn't name.
    saved = call(query, "list_saved_queries")
    assert saved.status_code == 200 and saved.json()["saved_queries"][0]["name"] == "revenue_by_region"
    assert saved.json()["untrusted"]["fields"] == ["saved_queries"] and "token" not in sent[-1]
    ran = query.post("/api/v1/projects/main/saved-queries/revenue_by_region/query", json={"limit": 10})
    assert ran.status_code == 200, ran.text
    assert ran.json()["rows"] == [["US", 120.0]] and ran.json()["saved_query"] == "revenue_by_region"
    assert sent[-1]["op"] == "query_saved_query" and sent[-1]["token"]
    assert sent[-1]["args"] == {"name": "revenue_by_region", "limit": 10}
    logged = sql.execute(
        "select tool, metrics, saved_query, row_count from semantic_queries order by id desc limit 1"
    ).fetchone()
    assert logged == {
        "tool": "query_saved_query",
        "metrics": ["revenue"],
        "saved_query": "revenue_by_region",
        "row_count": 1,
    }
    assert "<code>revenue_by_region</code>" in browser.get("/admin/projects/main").text

    # A viewer queries only an environment marked for viewers.
    fake_semantic(monkeypatch)
    viewer = make_viewer(app, browser)
    page = viewer.post(
        "/account/tokens", data={"label": "Viewer BI", "control_scope": "", "query": "on"}
    ).text
    viewer_token = agent(app, "duckbuild_" + page.split('value="duckbuild_')[1].split('"')[0])
    assert call(viewer_token, "list_metrics").status_code == 404
    sql.execute("update environments set for_viewers = true where slug = 'prod'")
    assert call(viewer_token, "list_metrics").status_code == 200


def test_queries_hold_no_database_connection_while_the_service_works(app, admin, sql, monkeypatch):
    """A query can take a minute, and the pool is shared with the web app. Several at once used to hold a connection
    each while they waited, and take a second to log, until the pool ran out and every one stalled."""
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    run_id = sql.execute(
        "insert into runs (environment_id, project_id, trigger, status)"
        " select id, project_id, 'manual', 'success' from environments where slug = 'prod' returning id"
    ).fetchone()["id"]
    serve_semantic(sql, run_id)
    token = make_token(browser, "BI app", scope="", query=True)
    pool = app.client.app.state.pool
    at_once = 8
    in_use: list[int] = []

    def held() -> None:
        # A connection the last call's token check just gave back can take a moment to be back in the pool.
        deadline = time.monotonic() + 1
        while True:
            stats = pool.get_stats()
            out = stats["pool_size"] - stats["pool_available"]
            if out == 0 or time.monotonic() > deadline:
                in_use.append(out)
                return
            time.sleep(0.01)

    # The service answers only once every query is waiting on it, so they're all in flight together.
    everyone = threading.Barrier(at_once, action=held, timeout=20)

    def transport(url, body, timeout):
        everyone.wait()
        return 200, json.dumps({"result": {"columns": [], "rows": [], "row_count": 0}}).encode()

    monkeypatch.setattr(semantic, "transport", transport)
    with ThreadPoolExecutor(at_once) as threads:
        answers = list(
            threads.map(
                lambda _: call(agent(app, token), "query_metrics", metrics=["revenue"]), range(at_once)
            )
        )
    assert [a.status_code for a in answers] == [200] * at_once
    assert in_use == [0]
    assert sql.execute("select count(*) as n from semantic_queries").fetchone()["n"] == at_once


def test_a_connection_the_semantic_layer_uses_cant_be_deleted(admin):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    reader = add_reader(browser)
    turn_on(browser, reader)
    refused = browser.post(f"/admin/connections/{reader}/delete", data={"confirm": "Semantic reader"})
    assert refused.status_code == 422 and "semantic layer of Main runs as this connection" in refused.text


def test_export_and_import_keep_the_semantic_layer(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    turn_on(browser, add_reader(browser), "semantic_models")
    doc = export(browser)
    assert doc["semantic_layer"] == {
        "environment": "prod",
        "connection": "Semantic reader",
        "tables": "semantic_models",
    }
    assert [c["name"] for c in doc["connections"]] == ["Prod writer", "Semantic reader"]
    # The kept share follows from the settings, so it isn't in the file on its own.
    assert not any(s["name"].endswith("_semantic") for e in doc["environments"] for s in e["shares"])

    response = upload(browser, doc, slug="copy", name="Copy")
    assert response.status_code in (200, 303), response.text
    copy = sql.execute(
        "select p.semantic_tables, e.slug, c.name from projects p join environments e on e.id = p.semantic_environment_id"
        " join connections c on c.id = p.semantic_connection_id where p.slug = 'copy'"
    ).fetchone()
    assert copy == {"semantic_tables": "semantic_models", "slug": "prod", "name": "Semantic reader"}
    assert sql.execute(
        "select 1 from environment_shares s join environments e on e.id = s.environment_id"
        " join projects p on p.id = e.project_id where p.slug = 'copy' and s.for_semantic and s.removed_at is null"
    ).fetchone()

    broken = upload(
        browser,
        doc | {"semantic_layer": {"environment": "nope", "connection": "x", "tables": "all"}},
        slug="c2",
        name="C2",
    )
    assert "isn&#39;t one in the file with a target database" in broken.text


def test_keygen_prints_the_semantic_key_pair(capsys, monkeypatch):
    import sys

    from duckbuild.__main__ import main

    monkeypatch.setattr(sys, "argv", ["duckbuild", "keygen"])
    main()
    out = capsys.readouterr().out
    public = out.split("DUCKBUILD_SEMANTIC_PUBLIC_KEY=")[1].split()[0]
    private = out.split("DUCKBUILD_SEMANTIC_PRIVATE_KEY=")[1].split()[0]
    assert sealing.open_sealed(private, sealing.seal(public, "x")) == "x"
    assert "DUCKBUILD_SECRETS_PRIVATE_KEY=" in out

    # An existing install adds only this pair, so its secrets keys can't be replaced by mistake.
    monkeypatch.setattr(sys, "argv", ["duckbuild", "keygen", "semantic"])
    main()
    out = capsys.readouterr().out
    assert "SECRETS" not in out and "DUCKBUILD_SEMANTIC_PRIVATE_KEY=" in out
    monkeypatch.setattr(sys, "argv", ["duckbuild", "keygen", "sign-in"])
    main()
    out = capsys.readouterr().out
    assert "SECRETS" not in out and "SEMANTIC" not in out and "DUCKBUILD_SIGN_IN_KEY=" in out


def test_a_refused_token_says_why_in_motherducks_words(monkeypatch):
    import io
    import urllib.error

    import pytest

    from duckbuild.worker import semantic as semantic_work
    from duckbuild.worker.errors import RunError

    said = {"message": ""}

    def refuse(request, timeout):
        body = io.BytesIO(json.dumps(said).encode())
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, body)

    monkeypatch.setattr(semantic_work.urllib.request, "urlopen", refuse)

    def refusal(message):
        said["message"] = message
        with pytest.raises(RunError) as refused:
            semantic_work.mint_read_token("md-token")
        return str(refused.value)

    # A read scaling token can't mint another, which MotherDuck calls a missing authorization.
    assert refusal("Client lacks platform authorization required for tokens.createShortLived") == (
        "MotherDuck refused to make a read-only token for this connection: Client lacks platform"
        " authorization required for tokens.createShortLived. " + semantic_work.NEEDS_FULL_TOKEN
    )
    assert refusal("Read-scaling tokens require a Business plan").endswith(semantic_work.NEEDS_PLAN)
    assert refusal("Something else") == (
        "MotherDuck refused to make a read-only token for this connection: Something else."
    )
