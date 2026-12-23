"""The docs site: rendered by the worker after each run, served to people who may read it."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from duckbuild import runs, tasks
from duckbuild.docs import content, graph
from duckbuild.docs import site as docs_site
from duckbuild.docs.build import Inputs, Resource, build_site, layer_of, meta_of
from duckbuild.docs.site import has_reference, is_reference, meta_label
from duckbuild.worker import docs as docs_work
from tests.conftest import git
from tests.test_runs_web import make_viewer
from tests.test_worker import TOKEN, log_text, make_env, make_job, run_row, task_log, task_row

SOURCES = [
    f"smartsheet.critical_dates.original_{name}"
    for name in (
        "final_entitlement_approval",
        "plat_and_site_permits_obtained",
        "close_on_ground",
        "sales_opening",
        "ld_start",
        "vertical_start",
        "first_settlement",
        "sell_settle_out",
    )
]
MANIFEST = {
    "metadata": {"project_name": "analytics"},
    "nodes": {
        "model.analytics.orders": {
            "resource_type": "model",
            "name": "orders",
            "package_name": "analytics",
            "original_file_path": "models/marts/orders.sql",
            "description": "One row per order. See [customers](model:customers).",
            "columns": {
                "id": {
                    "name": "id",
                    "description": "The **order's** key",
                    "data_type": "integer",
                    "config": {"meta": {"source": "Shop", "raw_html": "<b>bold</b>", "sources": SOURCES}},
                }
            },
            "meta": {
                "owner": ["Ada", "Grace"],
                "built_from": {
                    "shop.orders": ["order_id", "quantity"],
                    "raw_html": ["<b>one</b>"],
                },
                "internal": "not shown",
                "note": "Long. " * 60 + "The end.",
            },
            "database": "analytics_prod",
            "schema": "main",
            "alias": "orders",
            "config": {"materialized": "table"},
            "raw_code": "select * from {{ ref('customers') }}",
            "depends_on": {"nodes": ["model.analytics.customers"]},
        },
        "model.analytics.customers": {
            "resource_type": "model",
            "name": "customers",
            "package_name": "analytics",
            "original_file_path": "models/marts/customers.sql",
            "columns": {},
            "config": {"materialized": "view"},
        },
        "test.analytics.not_null_orders_id": {
            "resource_type": "test",
            "name": "not_null_orders_id",
            "column_name": "id",
            "attached_node": "model.analytics.orders",
            "test_metadata": {"name": "not_null", "kwargs": {}},
        },
    },
    "sources": {
        "source.analytics.raw.orders": {
            "resource_type": "source",
            "source_name": "raw",
            "name": "orders",
            "package_name": "analytics",
            "description": "Orders as they land",
        }
    },
    "metrics": {
        "metric.analytics.revenue": {
            "name": "revenue",
            "label": "Revenue",
            "type": "simple",
            "type_params": {"measure": {"name": "order_total"}},
            "config": {"meta": {"domain": "Finance"}},
            "package_name": "analytics",
        }
    },
    "semantic_models": {
        "semantic_model.analytics.orders": {
            "name": "orders",
            "depends_on": {"nodes": ["model.analytics.orders"]},
            "dimensions": [
                {
                    "name": "ordered_at",
                    "type": "time",
                    "label": "Ordered at",
                    "description": "When it was `placed`, by a [customer](model:customers).",
                }
            ],
            "measures": [{"name": "order_total", "agg": "sum"}],
        }
    },
    "macros": {
        "macro.analytics.cents": {
            "name": "cents",
            "package_name": "analytics",
            "macro_sql": "{% macro cents() %}{% endmacro %}",
        },
        "macro.dbt.run_query": {"name": "run_query", "package_name": "dbt"},
    },
    "child_map": {"model.analytics.customers": ["model.analytics.orders"]},
    "parent_map": {"model.analytics.orders": ["model.analytics.customers"]},
}


@pytest.fixture
def settings(settings, tmp_path):
    """The app serves docs from the same artifacts directory the worker fixture renders into."""
    return replace(settings, artifacts_dir=tmp_path / "artifacts")


def write_pages(pages: Path) -> None:
    (pages / "guides").mkdir(parents=True)
    (pages / "index.md").write_text(
        "# Handbook\n\nStart at [orders](model:orders) or [the guides](guides/index.md).\n"
    )
    (pages / "guides" / "index.md").write_text("---\ntitle: Guides\n---\n# Everything\n")
    (pages / "guides" / "metrics.md").write_text(
        "---\norder: 1\n---\n# Metrics\n\n[Back home](../index.md), [revenue](metric:revenue),"
        " [gone](nowhere.md) and ![a chart](chart.png)\n"
    )
    (pages / "guides" / "chart.png").write_bytes(b"\x89PNG")
    (pages / "raw.html").write_text(
        "<html><head><title>Raw page</title></head><body>"
        '<h2 onclick="steal()">Hello</h2><script>steal()</script>'
        '<a href="javascript:steal()">bad</a><p style="color: red; position: fixed">red</p>'
        '<iframe src="https://example.com"></iframe></body></html>'
    )
    (pages / "evil.js").write_text("steal()")
    (pages / "page.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'><script>steal()</script></svg>")


def build(tmp_path: Path, **overrides) -> tuple[Path, dict]:
    """Build the site into tmp_path/site, and return its directory and its data."""
    pages = tmp_path / "pages"
    if not pages.exists():
        write_pages(pages)
    out = tmp_path / "site"
    now = datetime.now(UTC)
    inputs = Inputs(
        manifest=MANIFEST,
        results={
            "model.analytics.orders": {"status": "success", "finished_at": now, "rows": 1200, "run_number": 4},
            "model.analytics.customers": {"status": "error", "finished_at": now, "rows": None, "run_number": 4},
            "test.analytics.not_null_orders_id": {
                "status": "pass",
                "finished_at": now,
                "rows": None,
                "run_number": 4,
            },
        },
        pages_dir=pages,
        git_sha="0123456789abcdef",
        rendered_at=now,
        **overrides,
    )
    built = build_site(inputs, out)
    (tmp_path / "broken.json").write_text(json.dumps(built.broken_links))
    return out, json.loads((out / "site.json").read_text())


# Building


def test_the_site_has_a_page_per_resource_and_project_macros_only(tmp_path):
    _, data = build(tmp_path)
    assert set(data["views"]) == {
        "lineage/",
        "models/orders/",
        "models/customers/",
        "sources/raw.orders/",
        "metrics/revenue/",
        "macros/cents/",
        "pages/",
        "pages/guides/",
        "pages/guides/metrics/",
        "pages/raw/",
    }
    orders = data["views"]["models/orders/"]
    assert orders["relation"] == "analytics_prod.main.orders"
    assert 'href="../customers/"' in orders["description_html"]
    assert orders["columns"][0]["tests"] == [{"name": "not_null", "column": "id", "status": "pass"}]
    assert orders["semantic_models"][0]["dimensions"][0]["label"] == "Ordered at"
    assert orders["metrics"][0]["path"] == "metrics/revenue/"
    resources = {r["path"]: r for r in data["resources"]}
    assert resources["models/orders/"]["result"]["rows"] == 1200
    assert resources["metrics/revenue/"]["domain"] == "Finance"


def test_column_and_dimension_descriptions_are_markdown(tmp_path):
    _, data = build(tmp_path)
    orders = data["views"]["models/orders/"]
    assert "<strong>order's</strong>" in orders["columns"][0]["description_html"]
    on_model = orders["semantic_models"][0]["dimensions"][0]["description_html"]
    on_metric = data["views"]["metrics/revenue/"]["dimensions"][0]["description_html"]
    assert "<code>placed</code>" in on_model and 'href="../customers/"' in on_model
    assert "<code>placed</code>" in on_metric and 'href="../../models/customers/"' in on_metric
    assert orders["semantic_models"][0]["measures"][0]["description_html"] == ""


def test_every_link_is_relative_so_the_site_works_wherever_it_is_served(tmp_path):
    _, data = build(tmp_path)
    page = data["views"]["pages/guides/metrics/"]["body_html"]
    assert 'href="../../"' in page  # ../index.md is the Pages tab's own page
    assert 'href="../../../metrics/revenue/"' in page
    assert 'src="../chart.png"' in page
    assert "<h1>" not in page  # Its title is the page's header
    home = data["views"]["pages/"]
    assert home["title"] == "Handbook"
    assert 'href="../models/orders/"' in home["body_html"] and 'href="guides/"' in home["body_html"]
    assert data["views"]["pages/guides/metrics/"]["crumbs"] == [
        {"title": "Handbook", "path": "pages/"},
        {"title": "Guides", "path": "pages/guides/"},
    ]


def test_links_that_go_nowhere_are_reported(tmp_path):
    build(tmp_path)
    broken = json.loads((tmp_path / "broken.json").read_text())
    assert broken == [{"page": "guides/metrics.md", "link": "nowhere.md"}]


def test_wikilinks_go_to_generated_pages(tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "index.md").write_text(
        "[[orders]], [[metric:revenue]], [[revenue]], [[raw.orders|raw orders]], [[gone]], `[[orders]]`,"
        " [[1]](#note) and x[[0]]\n\n| Model |\n| --- |\n| [[customers\\|who]] |\n"
    )
    _, data = build(tmp_path)
    html = data["views"]["pages/"]["body_html"]
    assert '<a href="../models/orders/">orders</a>' in html
    assert html.count('<a href="../metrics/revenue/">revenue</a>') == 2
    assert '<a href="../sources/raw.orders/">raw orders</a>' in html
    assert '<a href="../models/customers/">who</a>' in html
    # Code, ordinary links in brackets and anything that isn't a name are left alone.
    assert "<code>[[orders]]</code>" in html and '<a href="#note">[1]</a>' in html and "x[[0]]" in html
    assert "wiki:" not in html
    assert json.loads((tmp_path / "broken.json").read_text()) == [{"page": "index.md", "link": "[[gone]]"}]
    assert content.plain("See [[model:customers]].") == "See customers."


def test_summaries_read_as_plain_text():
    assert (
        content.plain("See [customers](model:customers). Uses `id`, mostly.")
        == "See customers. Uses id, mostly."
    )


def test_hand_written_html_is_sanitized(tmp_path):
    _, data = build(tmp_path)
    raw = data["views"]["pages/raw/"]
    assert "steal" not in raw["body_html"] and "onclick" not in raw["body_html"]
    assert "iframe" not in raw["body_html"]
    assert (
        '<h2 id="hello">Hello</h2>' in raw["body_html"] and '<p style="color:red">red</p>' in raw["body_html"]
    )
    assert raw["title"] == "Raw page"


def test_only_safe_files_are_published(tmp_path):
    site, _ = build(tmp_path)
    assert (site / "pages" / "guides" / "chart.png").is_file()
    assert (site / "pages" / "page.svg").is_file()  # Served sandboxed, so its script can't run
    assert not (site / "pages" / "evil.js").exists()


def test_symbolic_links_out_of_the_pages_directory_are_skipped(tmp_path):
    pages = tmp_path / "pages"
    write_pages(pages)
    secret = tmp_path / "secret.md"
    secret.write_text("# The worker's private key")
    (pages / "leak.md").symlink_to(secret)
    (pages / "linked").symlink_to(tmp_path)
    site, data = build(tmp_path)
    assert "pages/leak/" not in data["views"] and not (site / "pages" / "linked").exists()


def test_lineage_is_drawn_for_each_resource_and_the_whole_project(tmp_path):
    _, data = build(tmp_path)
    orders = data["views"]["models/orders/"]["graph_html"]
    assert '<svg class="docs-graph-svg"' in orders
    assert '<g class="graph-node layer-mart is-focus" data-node="n0" aria-current="page">' in orders
    assert '<a class="graph-node layer-mart" data-node="n1" href="../customers/">' in orders
    assert data["views"]["models/orders/"]["graph_groups"] == ["mart"]
    assert "status-danger" in orders  # customers failed its last build
    assert ">mart</text>" in orders  # Models go by their layer

    whole = data["views"]["lineage/"]["graph_html"]
    assert whole.count('class="graph-node ') == 3  # Two models and a source, no metric or macro
    assert 'href="../models/orders/"' in whole and 'href="../sources/raw.orders/"' in whole


def model(name: str, folder: str = "models", **node) -> Resource:
    return Resource(
        "model", f"model.p.{name}", name, "", {"original_file_path": f"{folder}/{name}.sql", **node}
    )


def test_a_graphs_column_widens_for_a_long_name():
    name = "stg_shop_orders__tasting_note_flavors"
    boxes = {"a": graph.Box("a", "orders", "model"), "b": graph.Box("b", name, "model", column=1)}
    svg = graph.draw(boxes, {("a", "b")}, "Lineage")
    assert f">{name}</text>" in svg
    widths = [int(w) for w in re.findall(r'width="(\d+)" height="44"', svg)]
    assert widths[0] == graph.MIN_WIDTH < widths[1]
    boxes = {"a": graph.Box("a", "x" * 60, "model")}
    assert "xxx…</text>" in graph.draw(boxes, set(), "Lineage")


def test_a_models_layer_comes_from_its_meta_folder_name_or_lineage():
    source, model_ = ["source.p.raw.orders"], ["model.p.upstream"]
    assert layer_of(model("orders", "models/marts/sales"), model_, []) == ("mart", "folder")
    assert layer_of(model("orders", "models/staging"), model_, []) == ("staging", "folder")
    assert layer_of(model("int_orders"), model_, ["model.p.x"]) == ("intermediate", "name")
    assert layer_of(model("dim_customers"), model_, ["model.p.x"]) == ("mart", "name")
    assert layer_of(model("fact_orders"), model_, ["model.p.x"]) == ("mart", "name")
    meta = model("stg_x", "models/staging", config={"meta": {"layer": "marts"}})
    assert layer_of(meta, source, []) == ("mart", "meta")
    # With nothing else to go on: from sources only is staging; used by a semantic model, or by nothing, a mart.
    assert layer_of(model("orders"), source, ["model.p.x"]) == ("staging", "lineage")
    assert layer_of(model("orders"), model_, ["semantic_model.p.orders", "model.p.x"]) == ("mart", "lineage")
    assert layer_of(model("orders"), model_, []) == ("mart", "lineage")
    assert layer_of(model("orders"), model_, ["model.p.x"]) == ("intermediate", "lineage")
    seed = Resource("seed", "seed.p.x", "x", "", {})
    assert layer_of(seed, [], []) == (None, None)


def chain(edges: dict[str, list[str]]):
    children: dict[str, list[str]] = {}
    for child, parents in edges.items():
        for p in parents:
            children.setdefault(p, []).append(child)
    return (lambda k: edges.get(k, [])), (lambda k: children.get(k, []))


def test_each_node_sits_one_column_past_the_furthest_thing_that_feeds_it():
    # a -> b -> d, a -> d, d -> e, and c (three steps up from e) is out of reach from d at depth 1.
    parents, children = chain({"b": ["a"], "d": ["a", "b"], "e": ["d"], "a": ["c"]})
    columns, edges = graph.neighborhood("d", parents, children, depth=2)
    assert columns == {"d": 0, "b": -1, "a": -2, "c": -3, "e": 1}
    assert ("a", "d") in edges and ("a", "b") in edges and ("d", "e") in edges

    columns, _ = graph.neighborhood("d", parents, children, depth=1)
    assert set(columns) == {"a", "b", "d", "e"}

    # A source that feeds only a late model sits just left of it, not at the far left.
    whole = graph.layers(["s", "a", "b", "c", "late"], chain({"b": ["a"], "c": ["b"], "late": ["c", "s"]})[0])
    assert whole == {"a": 0, "b": 1, "c": 2, "late": 3, "s": 2}


def test_a_crowded_column_folds_into_one_box():
    boxes = {"f": graph.Box("f", "focus", "model", focus=True)}
    boxes |= {
        f"c{i}": graph.Box(f"c{i}", f"child {i:02}", "model", href=f"c{i}/", column=1) for i in range(30)
    }
    svg = graph.draw(boxes, {("f", f"c{i}") for i in range(30)}, "Lineage", max_rows=12)
    assert svg.count('class="graph-node"') == 11
    assert "19 more" in svg


def test_relative_paths():
    assert content.relative("models/orders/", "sources/raw.x/") == "../../sources/raw.x/"
    assert content.relative("", "models/orders/") == "models/orders/"
    assert content.relative("models/", "") == "../"
    assert content.relative("models/orders/", "models/orders/") == "./"


# The worker


def open_pull_request(sql, number: int, sha: str) -> None:
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select id, %s, 'Change', 'https://example.com/pr', %s, 'open' from projects order by id limit 1",
        (number, sha),
    )


def run_with_manifest(worker, sql, keys, repo, **env) -> tuple[int, int]:
    (repo / "transform" / "fake_dbt.json").write_text(json.dumps({"manifest": MANIFEST}))
    write_pages(repo / "pages")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "docs")
    env_id = make_env(sql, keys, **env)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()
    return env_id, run_id


def test_a_run_renders_its_environments_docs(worker, sql, keys, repo):
    env_id, run_id = run_with_manifest(worker, sql, keys, repo)
    assert run_row(sql, run_id)["status"] == "success"
    site = sql.execute("select * from docs_sites where environment_id = %s", (env_id,)).fetchone()
    assert site["run_id"] == run_id and site["pr_number"] is None
    assert site["broken_links"] == [{"page": "guides/metrics.md", "link": "nowhere.md"}]
    build = worker.settings.artifacts_dir / "docs" / str(env_id) / site["build"]
    assert (build / "site.json").is_file() and (build / "pages" / "guides" / "chart.png").is_file()
    log = log_text(sql, run_id)
    assert "Updated the docs:" in log and "A link in guides/metrics.md goes nowhere: nowhere.md" in log

    # The next run switches to a new build and keeps the one before it, for anyone still reading it.
    first = site["build"]
    builds = []
    again = make_job(sql, env_id, name="Again")
    for _ in range(3):
        runs.enqueue_job(sql, again, "manual")
        worker.run_once()
        builds.append(
            sql.execute("select build from docs_sites where environment_id = %s", (env_id,)).fetchone()[
                "build"
            ]
        )
    kept = sorted(p.name for p in (worker.settings.artifacts_dir / "docs" / str(env_id)).iterdir())
    assert kept == sorted(builds[-2:]) and first not in kept


def test_a_query_leaves_the_docs_alone(worker, sql, keys, repo):
    env_id, _ = run_with_manifest(worker, sql, keys, repo)
    before = sql.execute("select build from docs_sites where environment_id = %s", (env_id,)).fetchone()
    run_id = runs.enqueue_job(
        sql, make_job(sql, env_id, name="Query", steps=["compile --inline 'select 1'"]), "manual"
    )
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "success"
    assert "Updated the docs" not in log_text(sql, run_id)
    after = sql.execute("select build from docs_sites where environment_id = %s", (env_id,)).fetchone()
    assert after == before


def test_a_docs_refresh_task_renders_the_docs_without_a_run(worker, sql, keys, repo):
    """A push to what an environment follows, with no job building it, refreshes its docs as a maintenance task:
    parsed from the new commit, and numbered apart from the runs."""
    env_id, run_id = run_with_manifest(worker, sql, keys, repo)
    git(repo, "commit", "-q", "--allow-empty", "-m", "later")
    task_id = tasks.refresh_docs(sql, env_id, "git")[1]
    assert worker.run_once()
    task = task_row(sql, task_id)
    log = task_log(sql, task_id)
    assert task["status"] == "success", log
    assert task["git_sha"] == git(repo, "rev-parse", "HEAD") and task["dbt_version"]
    assert "$ dbt parse" in log and "Updated the docs:" in log
    site = sql.execute("select * from docs_sites where environment_id = %s", (env_id,)).fetchone()
    assert (site["task_id"], site["run_id"]) == (task_id, None) and site["git_sha"] == task["git_sha"]
    assert (worker.settings.artifacts_dir / "docs" / str(env_id) / site["build"] / "site.json").is_file()
    # No run was used up: the next one follows straight on.
    assert runs.enqueue_job(sql, make_job(sql, env_id, name="Next"), "manual") == run_id + 1


def test_a_pull_request_run_renders_a_preview_and_cleanup_removes_it(worker, sql, keys, repo):
    env_id, _ = run_with_manifest(worker, sql, keys, repo)
    sha = git(repo, "rev-parse", "HEAD")
    open_pull_request(sql, 12, sha)
    pr_run = runs.enqueue(
        sql,
        environment_id=env_id,
        steps=[["build"]],
        trigger="pull_request",
        pr_number=12,
        pr_sha=sha,
        database_override="analytics_prod_pr_12",
    )
    worker.run_once()
    assert run_row(sql, pr_run)["status"] == "success", log_text(sql, pr_run)
    sites = {
        r["pr_number"]: r
        for r in sql.execute("select * from docs_sites where environment_id = %s", (env_id,))
    }
    assert set(sites) == {None, 12} and sites[12]["build"].startswith("pr12-")
    environment_build = sites[None]["build"]

    cleanup = tasks.enqueue(sql, environment_id=env_id, kind="cleanup", trigger="ci", pr_number=12)
    worker.run_once()
    assert "Removed the docs preview" in task_log(sql, cleanup)
    assert [r["pr_number"] for r in sql.execute("select pr_number from docs_sites")] == [None]
    kept = [p.name for p in (worker.settings.artifacts_dir / "docs" / str(env_id)).iterdir()]
    assert kept == [environment_build]


def test_a_cancelled_run_leaves_the_docs_alone(worker, sql, keys, repo):
    (repo / "transform" / "fake_dbt.json").write_text(json.dumps({"manifest": MANIFEST, "exit": 1}))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "fail")
    env_id = make_env(sql, keys)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()
    # A failed build's manifest is whole, so its docs are still rendered.
    assert run_row(sql, run_id)["status"] == "failed"
    assert sql.execute("select count(*) as n from docs_sites").fetchone()["n"] == 1


# Serving


@pytest.fixture
def served(app, admin, worker, sql, keys, repo):
    """Production (marked for viewers) and Staging, each with a rendered site, and a preview of Staging."""
    run_with_manifest(worker, sql, keys, repo, slug="prod", for_viewers=True)
    sql.execute("update environments set production = true where slug = 'prod'")
    staging = make_env(sql, keys, slug="staging")
    runs.enqueue_job(sql, make_job(sql, staging), "manual")
    worker.run_once()
    sha = git(repo, "rev-parse", "HEAD")
    open_pull_request(sql, 3, sha)
    runs.enqueue(
        sql,
        environment_id=staging,
        steps=[["build"]],
        trigger="pull_request",
        pr_number=3,
        pr_sha=sha,
        database_override="analytics_staging_pr_3",
    )
    worker.run_once()
    assert sql.execute("select count(*) as n from docs_sites").fetchone()["n"] == 3
    return admin[0]


def test_pages_are_rendered_in_the_app_with_a_strict_policy(served):
    page = served.get("/docs/prod/models/orders/")
    assert page.status_code == 200 and "analytics_prod.main.orders" in page.text
    assert 'class="sidebar"' in page.text  # The app's own layout, with its navigation
    assert '<span aria-current="page">orders</span>' in page.text  # Its trail back to the site
    assert 'href="/main/runs/' in page.text  # Operators and admins can follow it to the run
    assert "When it was <code>placed</code>" in page.text  # A dimension's description
    assert "When it was <code>placed</code>" in served.get("/docs/prod/metrics/revenue/").text
    policy = page.headers["content-security-policy"]
    assert (
        "script-src 'self'" in policy
        and "object-src 'none'" in policy
        and "unsafe-inline" not in policy.split("style-src")[0]
    )
    assert page.headers["x-content-type-options"] == "nosniff"

    # Prose links are relative to the page's own directory, so it needs its slash.
    redirect = served.get("/docs/prod/models/orders", follow_redirects=False)
    assert redirect.status_code == 308 and redirect.headers["location"] == "/docs/prod/models/orders/"
    assert served.get("/docs/prod", follow_redirects=False).headers["location"] == "/docs/prod/"

    svg = served.get("/docs/prod/pages/page.svg")
    assert (
        svg.headers["content-type"] == "image/svg+xml" and "sandbox" in svg.headers["content-security-policy"]
    )
    assert served.get("/docs/prod/site.json").status_code == 404


def section_nav(page: str) -> str:
    start = page.index('class="section-nav docs-nav"')
    return page[start : page.index("</nav>", start)]


def test_the_overview_leads_with_marts_and_metrics(served):
    page = served.get("/docs/prod/").text
    assert page.index('id="docs-marts"') < page.index('id="docs-metrics"')
    assert 'href="/docs/prod/models/orders/"' in page and 'href="/docs/prod/metrics/revenue/"' in page
    assert 'class="tabs' not in page
    # The other layers and kinds are at its foot, for a phone, where the sidebar's links are closed.
    more = page[page.index('id="docs-more"') :]
    assert 'href="/docs/prod/sources/"' in more and 'href="/docs/prod/macros/"' in more
    assert 'href="/docs/prod/marts/"' not in more and 'href="/docs/prod/staging/"' not in more


def test_the_sidebar_lists_the_site_with_marts_down_to_each_one_and_metrics_by_domain(served):
    nav = section_nav(served.get("/docs/prod/models/orders/").text)
    order = [
        'href="/docs/prod/"',
        "/docs/prod/lineage/",
        "/docs/prod/pages/guides/",
        "/docs/prod/marts/",
        "/docs/prod/metrics/",
        "/docs/prod/sources/",
        "/docs/prod/macros/",
    ]
    assert [nav.index(o) for o in order] == sorted(nav.index(o) for o in order)
    # Marts go down to each one; the current page is marked, and its group with it.
    assert 'href="/docs/prod/models/orders/" aria-current="page"' in nav
    assert 'href="/docs/prod/marts/" aria-current="true"' in nav
    # Metrics can run to hundreds, so they're listed by domain, never one by one; with just the one domain, not even
    # that.
    assert "/docs/prod/metrics/revenue/" not in nav and "folder-finance" not in nav
    assert "Writing Pages" in nav  # For operators and admins
    assert nav.index('class="docs-picker"') < nav.index('href="/docs/prod/"')  # The picker heads it


def test_each_layer_and_the_metrics_have_a_page_of_cards(served):
    marts = served.get("/docs/prod/marts/").text
    assert 'class="docs-cards docs-lanes"' in marts and 'href="/docs/prod/models/orders/"' in marts
    assert "One row per order." in marts  # The description, which the card clamps
    metrics = served.get("/docs/prod/metrics/").text
    assert 'id="folder-finance"' in metrics and "<h3>orders</h3>" in metrics  # By domain, then by model
    assert "<th>Status</th>" not in served.get("/docs/prod/sources/").text  # No source has a result
    assert served.get("/docs/prod/staging/").status_code == 404  # Nothing to list
    for path in ("sources/", "macros/", "lineage/", "pages/", "pages/guides/metrics/"):
        assert served.get(f"/docs/prod/{path}").status_code == 200, path


def test_all_models_have_a_page_that_the_sidebar_leaves_out(served):
    page = served.get("/docs/prod/models/")
    assert page.status_code == 200 and "<h1>Models" in page.text
    for name in ("orders", "customers"):
        assert f'<a class="docs-card" href="/docs/prod/models/{name}/">' in page.text
    assert '<h2>Marts <span class="docs-folder-count">2</span></h2>' in page.text  # By layer
    assert 'href="/docs/prod/models/"' not in section_nav(served.get("/docs/prod/").text)


def test_a_metric_without_a_domain_takes_its_models_folder():
    from types import SimpleNamespace

    from duckbuild.docs.build import _domain

    mart = SimpleNamespace(group="marts/job_cost", layer="mart")
    assert _domain({}, mart) == "Job Cost"
    assert _domain({"config": {"meta": {"domain": "Finance"}}}, mart) == "Finance"  # Its own meta wins
    assert _domain({}, SimpleNamespace(group="marts", layer="mart")) == "Other"  # The model's in no folder
    assert _domain({}, None) == "Other"


def test_intermediate_and_staging_list_only_their_folders():
    from duckbuild.docs.site import Site

    def model(name, layer, folder):
        return {"kind": "model", "layer": layer, "folder": folder, "title": name, "path": f"models/{name}/"}

    resources = [
        model("int_loose", "intermediate", ""),
        model("int_a", "intermediate", "finance"),
        model("int_b", "intermediate", "sales"),
        model("stg_one", "staging", "hubspot"),
        model("orders", "mart", ""),
    ]
    groups = {g["title"]: g for g in Site({}, resources, {}, {}).nav["groups"]}
    assert groups["Intermediate"]["loose"] == [] and len(groups["Intermediate"]["folders"]) == 2
    assert (
        groups["Staging"]["loose"] == [] and groups["Staging"]["folders"] == []
    )  # One folder: just the group
    assert [r["title"] for r in groups["Marts"]["loose"]] == ["orders"]


def test_folders_are_headed_and_anchored_by_name():
    from duckbuild.docs.build import folder_title
    from duckbuild.docs.site import folder_id, folders

    assert folder_title("finance/job_cost") == "Finance / Job Cost" and folder_title("HubSpot") == "HubSpot"
    assert folder_title("ga4_export/dbt_id") == "GA4 Export / dbt ID"
    assert folder_title("cost_of_sales") == "Cost of Sales"
    assert folder_title("acmesoft_orders", {"acmesoft": "AcmeSoft"}) == "AcmeSoft Orders"
    assert folder_id("finance/job_cost") == "folder-finance-job-cost"
    rows = [
        {"title": "b", "folder": "x", "folder_title": "Zed"},
        {"title": "a", "folder": ""},
        {"title": "c", "folder": "Other"},
        {"title": "d", "folder": "y", "folder_title": "Why"},
    ]
    grouped = folders(rows, "folder", last="Other")
    assert [r["title"] for r in grouped["loose"]] == ["a"]
    assert [(f["name"], f["title"]) for f in grouped["folders"]] == [
        ("y", "Why"),
        ("x", "Zed"),
        ("Other", "Other"),
    ]


def test_spellings_come_from_the_projects_prose():
    from duckbuild.docs.build import spellings

    manifest = {
        "nodes": {
            "model.p.a": {
                "description": "Orders from AcmeSoft, joined to HubSpot. AcmeSoft calls it a ticket. See stg_acmesoft.",
                "columns": {"c": {"description": "The AcmeSoft id, as Hubspot shows it to HubSpot users."}},
            },
            "model.p.b": {"description": "Total cost. COST is in dollars; the cost of each order."},
        },
        "sources": {
            "source.p.s": {"source_description": "Exported by ShopCo nightly", "description": "Shopco data"}
        },
        "docs": {"doc.p.d": {"block_contents": "A ShopCo field."}},
    }
    found = spellings(manifest)
    assert found["acmesoft"] == "AcmeSoft" and found["hubspot"] == "HubSpot" and found["shopco"] == "ShopCo"
    assert "cost" not in found  # Written in lowercase more often than in capitals


def test_the_command_palette_lists_the_sites_marts_and_metrics_first(served):
    menu = served.get("/palette", params={"docs": "/docs/prod/models/orders/"}).text
    docs = menu[menu.index("Main Docs") : menu.index("</section>")]
    assert (
        docs.index("/docs/prod/models/")
        < docs.index("/docs/prod/metrics/revenue/")
        < docs.index("/docs/prod/sources/")
    )
    assert "/docs/prod/pages/guides/" in docs
    everywhere = served.get("/palette").text
    assert 'aria-label="Main Docs"' not in everywhere  # Only the site's overview, under Pages.
    assert 'href="/docs/prod/"' in everywhere and "/docs/prod/models/" not in everywhere
    assert 'data-src="/palette?docs=/docs/prod/"' in served.get("/docs/prod/").text


def test_paths_outside_a_site_are_not_found(served):
    # (A client resolves a literal /../ itself; an encoded one reaches the server.)
    for path in (
        "/docs/prod/%2e%2e/%2e%2e/",
        "/docs/prod/models/%2e%2e/%2e%2e/%2e%2e/%2e%2e/etc/passwd",
        "/docs/prod/.hidden",
        "/docs/prod/models/nope/",
        "/docs/nowhere/",
    ):
        assert served.get(path).status_code == 404, path


def test_signed_out_visitors_are_sent_to_sign_in(app, served):
    response = app.browser().get("/docs/prod/models/orders/", follow_redirects=False)
    assert (
        response.status_code == 303
        and response.headers["location"] == "/login?next=/docs/prod/models/orders/"
    )


def test_viewers_read_only_the_docs_of_environments_marked_for_them(app, served):
    viewer = make_viewer(app, served)
    assert viewer.get("/docs/prod/").status_code == 200
    assert 'href="/main/runs/' not in viewer.get("/docs/prod/models/orders/").text
    assert viewer.get("/docs/staging/").status_code == 404
    assert viewer.get("/docs/staging/pr-3/").status_code == 404
    assert viewer.get("/docs", follow_redirects=False).headers["location"] == "/docs/prod/"
    operator = make_viewer(app, served, role="operator")
    assert operator.get("/docs/staging/pr-3/models/orders/").status_code == 200


def test_docs_opens_production_and_the_picker_has_the_rest(served, sql):
    assert served.get("/docs", follow_redirects=False).headers["location"] == "/docs/prod/"
    # Production is named by the project alone, the others by their environment too, previews by number.
    assert "<title>orders · Main Docs · Duckbuild</title>" in served.get("/docs/prod/models/orders/").text
    assert "<title>Main Docs · Staging · Duckbuild</title>" in served.get("/docs/staging/").text
    # Marked elsewhere, production moves, and Docs follows it.
    sql.execute("update environments set production = false")
    sql.execute("update environments set production = true where slug = 'staging'")
    assert served.get("/docs", follow_redirects=False).headers["location"] == "/docs/staging/"
    sql.execute("update environments set production = false")
    sql.execute("update environments set production = true where slug = 'prod'")
    page = served.get("/docs/prod/models/orders/").text
    picker = page[
        page.index('class="docs-picker"') : page.index("</details>", page.index('class="docs-picker"'))
    ]
    assert '<a href="/docs/prod/models/orders/" aria-current="page" data-picker-name="Prod">' in picker
    assert '<a href="/docs/staging/models/orders/" data-picker-name="Staging">' in picker
    # An open pull request's preview follows the environments, at the same page.
    assert '<li class="docs-picker-group" role="presentation">Pull Requests</li>' in picker
    assert 'href="/docs/staging/pr-3/models/orders/" title="Change" data-picker-name="#3">' in picker
    preview = served.get("/docs/staging/pr-3/").text
    assert "Main Docs · #3" in preview
    assert 'aria-current="page" title="Change" data-picker-name="#3">' in preview


def test_viewers_and_closed_pull_requests_are_left_out_of_the_picker(app, served, sql):
    viewer = make_viewer(app, served)
    assert "Pull Requests" not in viewer.get("/docs/prod/").text
    assert "pr-3" not in viewer.get("/docs/", follow_redirects=True).text
    sql.execute("update pull_requests set state = 'closed'")
    assert "Pull Requests" not in served.get("/docs/prod/").text
    assert "pr-3" not in served.get("/docs/", follow_redirects=True).text


def test_the_pages_directory_is_a_project_setting(admin, sql):
    browser, _ = admin
    form = {"name": "Main", "slug": "main", "repo_url": "https://example.com/a.git", "dbt_project_dir": "."}
    assert browser.post("/admin/projects/main", data={**form, "pages_dir": "."}).status_code == 422
    assert browser.post("/admin/projects/main", data={**form, "pages_dir": "../x"}).status_code == 422
    browser.post("/admin/projects/main", data={**form, "pages_dir": "docs/pages/"})
    assert sql.execute("select pages_dir from projects").fetchone()["pages_dir"] == "docs/pages"


def test_the_docs_show_the_meta_keys_the_project_chose(app, served, sql):
    assert "Grace" not in served.get("/docs/prod/models/orders/").text
    form = {"name": "Main", "slug": "main", "repo_url": "https://example.com/a.git", "dbt_project_dir": "."}
    too_many = ",".join(f"k{i}" for i in range(21))
    refused = served.post("/admin/projects/main", data={**form, "docs_meta_keys": too_many})
    assert refused.status_code == 422 and "Up to 20 keys" in refused.text
    served.post(
        "/admin/projects/main", data={**form, "docs_meta_keys": "meta.source, owner,raw_html,sources,, owner, note, unset"}
    )
    kept = sql.execute("select docs_meta_keys from projects where slug = 'main'").fetchone()
    assert kept["docs_meta_keys"] == "source, owner, raw_html, sources, note, unset"

    # At once, with no new build: a column's on its card, the model's in its details.
    page = served.get("/docs/prod/models/orders/").text
    card = page[page.index('<ul class="docs-fields">') :]
    labels = [card.index(f"<dt>{label}</dt>") for label in ("Source", "Raw HTML", "Sources")]
    assert labels == sorted(labels) and "<dt>Source</dt><dd>Shop</dd>" in card
    assert "<li>Ada</li><li>Grace</li>" in page
    # Long text is cut short until it's clicked.
    assert page.count("The end.") == 1 and 'class="docs-meta-text"' in page
    # A long list shows its first few, and folds the rest.
    before, folded = page.split("<summary>5 more</summary>")
    assert "close_<wbr>on_<wbr>ground" in before and "sales_<wbr>opening" not in before
    assert "smartsheet.<wbr>critical_<wbr>dates.<wbr>original_<wbr>sell_<wbr>settle_<wbr>out" in folded
    assert "Unset" not in page and "not shown" not in page
    # It's text, whatever its key is called.
    assert "&lt;b&gt;bold&lt;/b&gt;" in page and "<b>bold</b>" not in page


def test_meta_lists_by_name_are_groups():
    def value(v):
        return meta_of({"meta": {"sources": v}})[0][1]

    groups = [["shop.orders", ["order_id", "quantity"]], ["shop.products", ["2"]]]
    # As one mapping, or as items of a list, with plain items beside them.
    assert value({"shop.orders": ["order_id", "quantity"], "shop.products": [2, None]}) == groups
    assert value([{"shop.orders": ["order_id", "quantity"]}, {"shop.products": [2]}, "fx"]) == [*groups, "fx"]
    # A name with nothing under it is still a source.
    assert value({"shop.orders": []}) == [["shop.orders", []]]
    # Nested any other way, it's JSON.
    assert value({"team": "Finance"}) == '{"team": "Finance"}'
    assert value([{"a": {"b": ["c"]}}, {"d": [["e"]]}]) == ['{"a": {"b": ["c"]}}', '{"d": [["e"]]}']


def test_meta_keys_are_titled_like_a_person_would():
    titles = {
        "data_source": "Data Source",
        "contains_pii": "Contains PII",
        "source_of_truth": "Source of Truth",
        "built_by": "Built By",
        "dbt_owner_id": "dbt Owner ID",
        "refresh-sla": "Refresh SLA",
        "dataOwner": "dataOwner",
        "_": "_",
    }
    assert {k: meta_label(k) for k in titles} == titles
    assert meta_label("acmesoft_id", {"acmesoft": "AcmeSoft"}) == "AcmeSoft ID"


def test_which_meta_values_read_as_a_table_or_column():
    for name in ("shop.orders", "order_id", "a.b_c.d", "_loaded_at"):
        assert is_reference(name), name
    for text in ("Finance", "Sales Analytics", "1.5", "etc.", "See shop.orders", "half-even", "", "_x", ["a_b"]):
        assert not is_reference(text), text
    assert is_reference("quantity", beside=True) and not is_reference("Sales Analytics", beside=True)
    assert has_reference(["quantity", "order_id"]) and not has_reference(["Ada", ["shop.orders", []]])


def test_the_docs_show_meta_lists_by_name(app, served, sql):
    sql.execute("update projects set docs_meta_keys = 'built_from'")
    page = served.get("/docs/prod/models/orders/").text
    assert '<span class="docs-meta-group"><code class="docs-meta-name">shop.<wbr>orders</code></span>' in page
    # A plain word is a column's name under a source, and only text in a list of people.
    assert '<li><code class="docs-meta-name">quantity</code></li>' in page
    assert "&lt;b&gt;one&lt;/b&gt;" in page and "<b>one</b>" not in page


def test_the_api_reads_the_docs(app, served, sql):
    from jsonschema import Draft202012Validator

    from duckbuild.api import registry
    from tests.test_api import agent, call, make_token

    sql.execute("update projects set docs_meta_keys = 'source, owner, sources, built_from'")
    admin = agent(app, make_token(served))
    viewer = agent(app, make_token(make_viewer(app, served)))

    def checked(client, name, **args):
        response = call(client, name, **args)
        assert response.status_code == 200, response.text
        Draft202012Validator(registry.REGISTRY[name].output_schema).validate(response.json())
        return response.json()

    listed = checked(viewer, "list_docs")
    assert listed["environment"] == "prod" and listed["total"] == len(listed["docs"])
    assert {d["type"] for d in listed["docs"]} >= {"model", "metric", "source"}
    for doc in listed["docs"]:
        checked(viewer, "get_docs_page", path=doc["path"], include_code="true")
        assert served.get(doc["url"]).status_code == 200, doc
    first = checked(viewer, "list_docs", limit=1)
    assert first["next_offset"] == 1
    assert checked(viewer, "list_docs", limit=1, offset=1)["docs"] == listed["docs"][1:2]
    assert [d["name"] for d in checked(viewer, "list_docs", search="One row per", type="model")["docs"]] == [
        "orders"
    ]
    assert call(viewer, "list_docs", type="table").status_code == 400

    orders = checked(viewer, "get_docs_page", path="models/orders")
    assert orders["meta"] == {
        "owner": ["Ada", "Grace"],
        "built_from": [{"shop.orders": ["order_id", "quantity"]}, {"raw_html": ["<b>one</b>"]}],
    }
    (column,) = orders["columns"]
    assert column["meta"] == {"source": "Shop", "sources": SOURCES} and column["tests"][0]["name"] == "not_null"
    assert [p["path"] for p in orders["built_from"]] == ["models/customers/"]
    assert "code" not in orders
    with_code = checked(admin, "get_docs_page", path="models/orders", include_code="true")
    assert "ref('customers')" in with_code["code"]
    assert call(viewer, "get_docs_page", path="models/nope").status_code == 404

    # Only the docs marked for viewers, and what isn't theirs reads as what isn't there.
    hidden = call(viewer, "list_docs", environment="staging")
    absent = call(viewer, "list_docs", environment="nowhere")
    assert hidden.status_code == absent.status_code == 404
    said = hidden.json()["error"]["message"]
    assert said.replace("staging", "nowhere") == absent.json()["error"]["message"]
    assert call(viewer, "list_docs", environment="staging", pull_request=3).status_code == 404
    assert checked(admin, "list_docs", environment="staging")["environment"] == "staging"
    preview = checked(admin, "list_docs", pull_request=3)
    assert preview["pull_request"] == 3 and "/pr-3/" in preview["docs"][0]["url"]
    sql.execute("update environments set for_viewers = false")
    assert call(viewer, "list_docs").status_code == 404


def test_the_token_never_reaches_the_rendered_site(worker, sql, keys, repo):
    run_with_manifest(worker, sql, keys, repo)
    for file in (worker.settings.artifacts_dir / "docs").rglob("*"):
        if file.is_file():
            assert TOKEN.encode() not in file.read_bytes()


def test_a_build_this_version_cannot_read_asks_for_a_rebuild(app, served, sql, worker):
    row = sql.execute("select * from docs_sites where pr_number is null order by id limit 1").fetchone()
    (
        worker.settings.artifacts_dir / "docs" / str(row["environment_id"]) / row["build"] / "site.json"
    ).unlink()
    page = served.get("/docs/prod/")
    assert page.status_code == 200 and "These Docs Need Rebuilding" in page.text
    assert (
        served.get("/docs/prod/models/orders/", follow_redirects=False).headers["location"] == "/docs/prod/"
    )

    runs_before = sql.execute("select count(*) as n from runs").fetchone()["n"]
    rebuilt = served.post("/docs/prod/rebuild", follow_redirects=False)
    task = sql.execute("select * from tasks order by id desc limit 1").fetchone()
    # It stays on the docs, whose button shows the refresh going.
    assert rebuilt.headers["location"] == "/docs/prod/"
    assert f'hx-get="/docs/prod/rebuild?task={task["id"]}"' in served.get("/docs/prod/").text
    assert (task["kind"], task["trigger"]) == ("docs", "manual")
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == runs_before
    # Asking again while that refresh waits doesn't queue another.
    served.post("/docs/prod/rebuild")
    assert sql.execute("select max(id) as id from tasks").fetchone()["id"] == task["id"]
    assert served.get(f"/tasks/{task['id']}").status_code == 200
    # Listed on its environment's page, under Maintenance, not with the runs.
    env_page = served.get("/main/prod").text
    assert "<h2>Maintenance</h2>" in env_page and f'href="/tasks/{task["id"]}"' in env_page
    assert "Refresh Docs" not in served.get("/runs").text
    assert make_viewer(app, served).post("/docs/prod/rebuild").status_code in (403, 404)


def test_docs_an_update_cannot_read_are_refreshed(app, served, sql, worker):
    artifacts = worker.settings.artifacts_dir
    assert docs_work.refresh_unreadable(sql, artifacts) == 0
    row = sql.execute("select * from docs_sites where pr_number is null order by id limit 1").fetchone()
    file = artifacts / "docs" / str(row["environment_id"]) / row["build"] / "site.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), "format": 1}))
    docs_site.load.cache_clear()

    sql.execute("update environments set production = false, active = false where id = %s", (row["environment_id"],))
    assert docs_work.refresh_unreadable(sql, artifacts) == 0
    sql.execute("update environments set active = true where id = %s", (row["environment_id"],))
    assert docs_work.refresh_unreadable(sql, artifacts) == 1
    task = sql.execute("select * from tasks order by id desc limit 1").fetchone()
    assert (task["kind"], task["trigger"], task["environment_id"]) == ("docs", "update", row["environment_id"])
    assert "are being rebuilt now" in make_viewer(app, served).get("/docs/prod/").text
    # Starting again while it waits doesn't queue another.
    assert docs_work.refresh_unreadable(sql, artifacts) == 0
    assert worker.run_once()
    assert "Need Rebuilding" not in served.get("/docs/prod/").text
    assert docs_work.refresh_unreadable(sql, artifacts) == 0


def test_the_refresh_button_turns_until_the_docs_are_built(app, served, sql, worker):
    assert "fa-spin" not in served.get("/docs/prod/").text
    button = served.post("/docs/prod/rebuild", headers={"HX-Request": "true"}).text
    task = sql.execute("select * from tasks order by id desc limit 1").fetchone()
    poll = f"/docs/prod/rebuild?task={task['id']}"
    assert button.lstrip().startswith("<form") and "fa-rotate fa-spin" in button and f'hx-get="{poll}"' in button
    # Coming back to the docs, it's still turning.
    assert "fa-rotate fa-spin" in served.get("/docs/prod/").text
    # Nothing changes while it's going, so the arrows never jump; then the page reloads.
    assert served.get(poll).status_code == 204
    worker.run_once()
    assert served.get(poll).headers["hx-refresh"] == "true"
    assert "fa-spin" not in served.get("/docs/prod/").text

    # One that fails says so, and can be tried again.
    sql.execute("update tasks set status = 'error' where id = %s", (task["id"],))
    failed = served.get(poll)
    assert "hx-refresh" not in failed.headers and "fa-spin" not in failed.text
    assert f'href="/tasks/{task["id"]}"' in failed.text and 'hx-post="/docs/prod/rebuild"' in failed.text
    # Another environment's task isn't this site's, and viewers have no button to ask for.
    assert served.get(f"/docs/staging/rebuild?task={task['id']}").status_code == 404
    assert make_viewer(app, served).get(poll).status_code == 403


def test_operators_refresh_docs_without_a_job(app, served, sql):
    overview = served.get("/docs/prod/").text
    assert 'action="/docs/prod/rebuild"' in overview and "Refresh Docs" in overview
    viewer = make_viewer(app, served)
    assert "Refresh Docs" not in viewer.get("/docs/prod/").text
    env_page = served.get("/main/prod").text
    assert 'prod/refresh-docs"' in env_page

    runs_before = sql.execute("select count(*) as n from runs").fetchone()["n"]
    queued = served.post("/main/prod/refresh-docs", follow_redirects=False)
    task = sql.execute("select * from tasks order by id desc limit 1").fetchone()
    assert queued.headers["location"] == "/prod#maintenance"
    env_page = served.get("/prod").text
    assert "fa-rotate fa-spin" in env_page and 'aria-busy="true"' in env_page
    assert (task["kind"], task["trigger"], task["status"]) == ("docs", "manual", "queued")
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == runs_before
    served.post("/main/prod/refresh-docs")
    assert sql.execute("select max(id) as id from tasks").fetchone()["id"] == task["id"]
    assert viewer.post("/main/prod/refresh-docs").status_code in (403, 404)
    served.post(f"/tasks/{task['id']}/cancel")


def test_model_pages_have_a_filter_over_their_tables(served):
    page = served.get("/docs/prod/models/orders/").text
    assert 'data-docs-filter role="search" hidden' in page
    assert page.count("data-filter-row") >= 3 and "data-filter-group" in page


def test_a_semantic_model_has_its_own_color_in_a_graph(tmp_path):
    orders, semantic, exposure = "model.analytics.orders", "semantic_model.analytics.orders", "exposure.analytics.board"
    manifest = {**MANIFEST, "child_map": {**MANIFEST["child_map"], orders: [semantic, exposure]}}
    manifest["parent_map"] = {**MANIFEST["parent_map"], semantic: [orders], exposure: [orders]}
    build_site(
        Inputs(
            manifest=manifest,
            results={},
            catalog=None,
            pages_dir=None,
            git_sha=None,
            git_ref=None,
            rendered_at=datetime.now(UTC),
        ),
        tmp_path / "site",
    )
    view = json.loads((tmp_path / "site" / "site.json").read_text())["views"]["models/orders/"]
    # It has no page of its own, and neither has an exposure, which stays with the rest.
    assert "graph-node layer-semantic_model" in view["graph_html"] and "layer-other" in view["graph_html"]
    assert view["graph_groups"] == ["mart", "semantic_model", "other"]


def test_graphs_are_colored_by_status_or_by_layer_as_the_reader_last_chose(app, served):
    page = served.get("/docs/prod/models/orders/").text
    assert '<input type="radio" name="graph-color" value="status" checked>' in page and "Color By" in page
    assert '<span class="docs-swatch layer-mart"></span>Mart' in page
    served.cookies.set("duckbuild_graph_color", "layer")
    page = served.get("/docs/prod/lineage/").text
    assert '<input type="radio" name="graph-color" value="layer" checked>' in page
    assert '<span class="docs-swatch layer-source"></span>Source' in page


def test_only_the_whole_projects_graph_opens_over_the_full_window(served):
    page = served.get("/docs/prod/lineage/").text
    assert 'aria-label="Full Window"' in page and '<dialog class="docs-graph-full"' in page
    assert "Full Window" not in served.get("/docs/prod/models/orders/").text


def test_the_filters_hint_gives_way_to_a_clear_button(served):
    page = served.get("/docs/prod/models/orders/").text
    box = page[page.index("data-docs-filter") : page.index("filter-box-empty")]
    assert '<kbd class="filter-box-hint" aria-hidden="true">/</kbd>' in box
    assert 'class="filter-box-clear" type="button" aria-label="Clear the Filter" hidden' in box


def test_a_node_skipped_after_an_upstream_failure_keeps_its_last_real_result(sql, keys):
    from duckbuild import runs
    from duckbuild.worker.docs import latest_results
    from tests.test_worker import make_env, make_job

    env = make_env(sql, keys)
    job = make_job(sql, env)

    def finished(nodes, minutes_ago):
        run = runs.enqueue_job(sql, job, "manual")
        sql.execute(
            "update runs set status = 'failed', finished_at = now() - make_interval(mins => %s) where id = %s",
            (minutes_ago, run),
        )
        for unique_id, status in nodes.items():
            sql.execute(
                "insert into run_nodes (run_id, step, unique_id, resource_type, status) values (%s, 1, %s, 'model', %s)",
                (run, unique_id, status),
            )
        return run

    first = finished({"model.shop.stg": "success", "model.shop.orders": "success"}, 10)
    second = finished(
        {"model.shop.stg": "error", "model.shop.orders": "skipped", "model.shop.new": "skipped"}, 1
    )
    latest = latest_results(sql, env, second, None)
    assert latest["model.shop.stg"]["status"] == "error"
    assert (latest["model.shop.orders"]["status"], latest["model.shop.orders"]["run_number"]) == (
        "success",
        first,
    )
    assert "model.shop.new" not in latest  # Never built: it shows as not run.


def test_headings_get_githubs_anchors_without_taking_one_already_used():
    html, contents = content.anchor_headings(
        content.markdown(
            "## How `total_actual` behaves\n\n## How `total_actual` behaves\n\n"
            '<h2 id="mine">Mine</h2>\n\n## Sidebar\n\n### Not listed\n'
        )
    )
    assert '<h2 id="how-total_actual-behaves">' in html and '<h2 id="how-total_actual-behaves-1">' in html
    # The app's own ids are taken, and an id the author gave is kept.
    assert '<h2 id="sidebar-1">' in html and '<h2 id="mine">' in html
    assert [h["id"] for h in contents] == [
        "how-total_actual-behaves",
        "how-total_actual-behaves-1",
        "mine",
        "sidebar-1",
    ]
    assert contents[0]["title"] == "How total_actual behaves"


def test_githubs_alerts_are_callouts_and_a_plain_quote_stays_one():
    html = content.markdown("> [!WARNING]\n> Mind the *seed*.\n\n> [!tip]\n\n> Just a quote.\n")
    assert (
        '<blockquote class="callout warning">\n<p class="callout-title">Warning</p>\n<p>Mind the <em>seed</em>.</p>'
        in html
    )
    assert '<blockquote class="callout tip">\n<p class="callout-title">Tip</p>\n</blockquote>' in html
    assert "<blockquote>\n<p>Just a quote.</p>" in html
    # A kind followed by text on the same line isn't an alert, as on GitHub.
    assert "callout" not in content.markdown("> [!NOTE] inline\n")


def test_an_image_on_its_own_is_a_figure_captioned_by_its_title():
    html = content.markdown(
        '![Flow](flow.svg "How <revenue> flows")\n\nText ![icon](i.png)\n\n- ![x](x.png)\n'
    )
    assert '<figure><img src="flow.svg" alt="Flow" title="How &lt;revenue&gt; flows">' in html
    assert "<figcaption>How &lt;revenue&gt; flows</figcaption></figure>" in html
    assert html.count("<figure>") == 1


def test_a_page_has_its_description_and_contents(tmp_path):
    pages = tmp_path / "long"
    pages.mkdir()
    (pages / "report.md").write_text(
        "---\ntitle: Report\ndescription: What it says.\n---\n## One\n\n## Two\n\n## Three\n"
    )
    from duckbuild.docs.build import Linker, read_page

    linker = Linker([], {}, set())
    report = read_page("report.md", pages / "report.md", linker)
    assert report.description == "What it says."
    assert [h["id"] for h in report.contents] == ["one", "two", "three"]


def test_operators_read_the_guide_to_writing_pages(app, served):
    page = served.get("/writing-pages")
    assert page.status_code == 200
    assert '<blockquote class="callout note">' in page.text and 'class="docs-contents"' in page.text
    assert "get_pages_guide" in page.text
    assert make_viewer(app, served).get("/writing-pages", follow_redirects=False).status_code == 403


def test_pages_lead_the_overview_and_the_sidebar(served):
    overview = served.get("/docs/prod/").text
    assert overview.index('id="docs-pages"') < overview.index('id="docs-marts"')
    page = served.get("/docs/prod/pages/guides/metrics/").text
    nav = section_nav(page)
    assert nav.index("/docs/prod/pages/guides/metrics/") < nav.index("/docs/prod/marts/")
    assert 'href="/docs/prod/pages/guides/metrics/" aria-current="page"' in nav
    assert "<details open>" in nav  # Its folder opens to it
    assert "docs-pages-nav" not in page  # The tree is in the sidebar, not beside the page


def test_the_sidebar_column_slides_out_only_arriving_from_a_page_without_it(served):
    def opening(came_from):
        page = served.get("/docs/prod/models/orders/", headers={"referer": came_from}).text
        return (
            "section-opening" in page[: page.index("<head")]
            or "section-from-expanded" in page[: page.index("<head")]
        )

    assert opening("http://testserver/runs")
    # From the expanded sidebar it fades in instead, and from the rail it slides.
    assert (
        "section-from-expanded"
        in served.get("/docs/prod/", headers={"referer": "http://testserver/runs"}).text
    )
    served.cookies.set("duckbuild_rail", "1")
    assert (
        'rail section-opening"'
        in served.get("/docs/prod/", headers={"referer": "http://testserver/runs"}).text
    )
    assert not opening("http://testserver/docs/prod/")  # The column was already out.
    assert not opening("http://testserver/admin/projects")
    assert not opening("https://elsewhere.example/runs")
    assert "section-opening" not in served.get("/runs", headers={"referer": "http://testserver/"}).text
    # A reload sends the first visit's Referer again, but the page was already the last one shown: nothing moves.
    served.cookies.set("duckbuild_page", "/docs/prod/")
    assert (
        "section-opening" not in served.get("/docs/prod/", headers={"referer": "http://testserver/runs"}).text
    )
    served.cookies.delete("duckbuild_page")
    # Leaving for a page without it, it slides back.
    runs = served.get("/runs", headers={"referer": "http://testserver/docs/prod/"}).text
    assert "section-closing" in runs[: runs.index("<head")]
    assert "section-closing" not in served.get("/runs", headers={"referer": "http://testserver/jobs"}).text
