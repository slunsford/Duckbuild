"""What the palette completes in a dbt command: the names in an environment's manifest, and dbt's commands and options."""

import json
import re
from dataclasses import replace
from pathlib import Path

from duckbuild import selection, steps
from tests.test_custom_runs import _prod
from tests.test_runs_web import make_viewer

MANIFEST = {
    "metadata": {"project_name": "shop"},
    "nodes": {
        "model.shop.stg_orders": {
            "name": "stg_orders",
            "resource_type": "model",
            "package_name": "shop",
            "fqn": ["shop", "staging", "web", "stg_orders"],
            "original_file_path": "models/staging/web/stg_orders.sql",
            "tags": ["daily"],
            "config": {"materialized": "view"},
        },
        "model.helper.dates": {
            "name": "dates",
            "resource_type": "model",
            "package_name": "helper",
            "fqn": ["helper", "dates"],
            "original_file_path": "models/dates.sql",
            "config": {"materialized": "table"},
        },
        "test.shop.not_null_stg_orders_id": {
            "name": "not_null_stg_orders_id",
            "resource_type": "test",
            "package_name": "shop",
            "fqn": ["shop", "staging", "web", "not_null_stg_orders_id"],
            "original_file_path": "models/staging/web/web.yml",
        },
    },
    "sources": {"source.shop.web.orders": {"source_name": "web", "name": "orders", "tags": ["raw"]}},
    "macros": {
        "macro.shop.grant": {"name": "grant", "package_name": "shop"},
        "macro.dbt.run": {"name": "run", "package_name": "dbt"},
    },
}


def test_names_are_the_ones_dbt_selects_by():
    names = selection.names(MANIFEST)
    assert names["nodes"] == [
        # A package's nodes go by its name, and its files aren't at a path the project has.
        {"name": "dates", "kind": "model", "fqn": "helper.dates", "path": ""},
        {
            "name": "stg_orders",
            "kind": "model",
            "fqn": "staging.web.stg_orders",
            "path": "models/staging/web/stg_orders.sql",
        },
    ]
    assert names["sources"] == ["web.orders"] and names["tags"] == ["daily", "raw"]
    assert names["materialized"] == ["table", "view"] and names["macros"] == ["grant"]


def test_an_operator_gets_an_environments_names(app, admin, sql, tmp_path):
    browser, _ = admin
    state = browser.app.state
    state.settings = replace(state.settings, artifacts_dir=tmp_path)
    env_id = _prod(browser, sql)
    path = f"/runs/command/names?environment={env_id}"
    assert browser.get(path).json() == {}, "nothing has been built to read them from"

    run_id = sql.execute(
        "insert into runs (environment_id, project_id, trigger) select id, project_id, 'manual' from environments"
        " where id = %s returning id",
        (env_id,),
    ).fetchone()["id"]
    sql.execute("insert into environment_state (environment_id, run_id) values (%s, %s)", (env_id, run_id))
    kept = tmp_path / "runs" / str(run_id)
    kept.mkdir(parents=True)
    (kept / "manifest.json").write_text(json.dumps(MANIFEST))
    assert browser.get(path).json()["sources"] == ["web.orders"]

    assert browser.get("/runs/command/names?environment=999").status_code == 404
    assert make_viewer(app, browser).get(path).status_code == 403


def test_only_what_a_command_can_have_is_suggested():
    script = (Path(selection.__file__).parent / "static/js/dbt-complete.js").read_text()
    listed = script[script.index("const COMMANDS") : script.index("const VERBS")]
    commands = set(re.findall(r'^    "?([a-z-]+)"?: "', listed, re.M))
    assert "build" in commands and commands <= steps.ALLOWED
    options = set(re.findall(r'^    "(--[a-z-]+)": \{', script, re.M))
    assert "--select" in options and not options & set(steps.RESERVED)
