from datetime import UTC, datetime

from duckbuild import reconcile
from duckbuild.scheduler import Scheduler
from tests.test_environments import ENV

# The planner, on plain data


def env(id=1, connection_id=1, target="analytics_prod", databases=(), shares=(), imported=True):
    return {
        "id": id,
        "name": f"Env {id}",
        "connection_id": connection_id,
        "connection_name": f"Conn {connection_id}",
        "target_database": target,
        "raw_database": None,
        "imported_at": datetime.now(UTC) if imported else None,
        "databases": [{"id": i, "name": n, "removed": r} for i, (n, r) in enumerate(databases, 100)],
        "shares": [
            {
                "id": i,
                "name": s[0],
                "database": s[1],
                "access": s[2] if len(s) > 2 else "restricted",
                "visibility": "hidden",
                "update_mode": "automatic",
                "removed": s[4] if len(s) > 4 else False,
                "grants": s[3] if len(s) > 3 else [],
            }
            for i, s in enumerate(shares, 200)
        ],
    }


def seen_share(name, database, grants=(), access="restricted"):
    return {
        "name": name,
        "database": database,
        "access": access,
        "visibility": "hidden",
        "update": "automatic",
        "grants": [list(g) for g in grants],
    }


def claimed_for(envs, extra_databases=()):
    out = {}
    for e in envs:
        c = out.setdefault(
            e["connection_id"],
            {
                "databases": set(),
                "shares": set(),
                "targets": set(),
                "environments": set(),
                "kept_shares": set(),
                "kept_databases": set(),
            },
        )
        c["targets"].add(e["target_database"])
        c["environments"].add(e["id"])
        c["databases"] |= {e["target_database"], *(d["name"] for d in e["databases"]), *extra_databases}
        c["shares"] |= {s["name"] for s in e["shares"]}
        c["kept_databases"] |= {
            e["target_database"],
            *(d["name"] for d in e["databases"] if not d["removed"]),
        }
        c["kept_shares"] |= {s["name"] for s in e["shares"] if not s["removed"]}
    return out


def plan_for(envs, observed, **kw):
    return reconcile.plan(envs, observed, claimed_for(envs, **kw))


def test_plan_creates_what_is_missing_in_dependency_order():
    e = env(
        databases=[("analytics_marts", False)],
        shares=[("marts", "analytics_marts", "restricted", [["role", "analysts"], ["user", "ada"]])],
    )
    ops, findings, forget = plan_for([e], {"1": {"databases": [], "shares": []}})
    assert [o["summary"] for o in ops] == [
        "Create database analytics_marts",
        "Create database analytics_prod",
        "Create share marts from analytics_marts (restricted, hidden, automatic updates)",
        "Grant read on marts to role analysts",
        "Grant read on marts to user ada",
    ]
    assert ops[2]["statements"] == [
        'create share if not exists "marts" from "analytics_marts"'
        " (ACCESS RESTRICTED, VISIBILITY HIDDEN, UPDATE AUTOMATIC)"
    ]
    assert ops[3]["statements"] == ['grant read on share "marts" to role "analysts"']
    assert not any(o["confirm"] for o in ops)
    assert [o["id"] for o in ops] == [1, 2, 3, 4, 5]
    assert findings == [] and forget == []


def test_plan_grants_and_revokes_to_match_and_leaves_a_matching_account_alone():
    e = env(shares=[("marts", "analytics_prod", "restricted", [["role", "analysts"]])])
    matching = {
        "databases": ["analytics_prod"],
        "shares": [seen_share("marts", "analytics_prod", [("role", "analysts")])],
    }
    assert plan_for([e], {"1": matching}) == ([], [], [])

    drifted = {
        "databases": ["analytics_prod"],
        "shares": [seen_share("marts", "analytics_prod", [("user", "mallory")])],
    }
    ops, _, _ = plan_for([e], {"1": drifted})
    assert [o["summary"] for o in ops] == [
        "Grant read on marts to role analysts",
        "Revoke read on marts from user mallory",
    ]
    assert ops[1]["statements"] == ['revoke read on share "marts" from user "mallory"']


def test_drops_and_replacements_always_need_confirming():
    e = env(
        databases=[("old_db", True), ("gone_db", True)],
        shares=[
            ("old_share", "old_db", "restricted", [], True),
            ("gone_share", "gone_db", "restricted", [], True),
            ("marts", "analytics_prod", "organization"),
        ],
    )
    e["shares"][2]["visibility"] = "discoverable"
    observed = {
        "databases": ["analytics_prod", "old_db"],
        "shares": [seen_share("old_share", "old_db"), seen_share("marts", "analytics_prod")],
    }
    ops, _, forget = plan_for([e], {"1": observed})
    assert [(o["summary"], o["confirm"]) for o in ops] == [
        ("Replace share marts: access restricted → organization, visibility hidden → discoverable", True),
        ("Drop share old_share", True),
        ("Drop database old_db", True),
    ]
    assert ops[0]["statements"][0].startswith('create or replace share "marts" from "analytics_prod"')
    assert ops[2]["record_table"] == "environment_databases"
    # Removed records whose database or share is already gone are forgotten, with nothing to drop.
    assert {(f["table"], f["id"]) for f in forget} == {
        ("environment_databases", 101),
        ("environment_shares", 201),
    }


def test_unrecorded_things_are_findings_never_operations():
    e = env()
    observed = {
        "databases": ["analytics_prod", "scratch", "analytics_prod_pr_12", "made_by_other_project"],
        "shares": [seen_share("loose", "analytics_prod"), seen_share("orphan", "scratch")],
    }
    ops, findings, _ = plan_for([e], {"1": observed}, extra_databases={"made_by_other_project"})
    assert ops == []
    assert [(f["kind"], f["name"]) for f in findings] == [
        ("unrecorded_database", "scratch"),
        ("unrecorded_share", "loose"),
        ("unrecorded_share", "orphan"),
    ]
    # A share can be adopted only by the environment that owns its database.
    assert findings[1]["candidates"] == [{"id": 1, "name": "Env 1"}]
    assert findings[2]["candidates"] == []


def test_my_db_and_the_history_database_are_never_adopted_or_dropped():
    e = env(databases=[("my_db", True)])
    ops, findings, forget = plan_for(
        [e], {"1": {"databases": ["analytics_prod", "my_db", "MY_DB", "duckbuild"], "shares": []}}
    )
    assert ops == []
    assert findings == []
    # A record of it that's been removed is forgotten, and the database left alone.
    assert [f["table"] for f in forget] == ["environment_databases"]
    assert reconcile.protected_problem("my_db")
    assert reconcile.protected_problem("analytics_prod") is None


def test_the_history_environment_owns_duckbuild_and_its_shares():
    e = env(shares=[("run_history", "duckbuild", "restricted", [["role", "analysts"]])]) | {"history": True}
    claimed = claimed_for([e])
    claimed[1]["databases"].add("duckbuild")
    claimed[1]["kept_databases"].add("duckbuild")
    ops, findings, _ = reconcile.plan([e], {"1": {"databases": ["analytics_prod"], "shares": []}}, claimed)
    assert [o["summary"] for o in ops] == [
        "Create database duckbuild",
        "Create share run_history from duckbuild (restricted, hidden, automatic updates)",
        "Grant read on run_history to role analysts",
    ]
    assert findings == []

    # A share of it made by hand can be adopted by that environment only, and the database is never dropped.
    other = env(2)
    observed = {"databases": ["analytics_prod", "duckbuild"], "shares": [seen_share("loose", "duckbuild")]}
    ops, findings, _ = reconcile.plan([e, other], {"1": observed}, claimed | claimed_for([other]))
    assert [(f["kind"], f["candidates"]) for f in findings] == [
        ("unrecorded_share", [{"id": 1, "name": "Env 1"}])
    ]
    assert all(o["action"] != "drop_database" for o in ops)


def test_first_read_never_adopts_my_db_or_duckbuild():
    e = env(imported=False)
    observed = {"1": {"databases": ["analytics_prod", "my_db", "duckbuild", "legacy"], "shares": []}}
    adopted = reconcile.imports([e], observed, claimed_for([e]))
    assert [a["name"] for a in adopted] == ["legacy"]


def test_a_connection_that_cant_be_read_is_reported_once_and_planned_for_nothing():
    envs = [env(1), env(2, target="analytics_stage")]
    ops, findings, _ = plan_for(envs, {"1": {"error": "Couldn't connect"}})
    assert ops == []
    assert findings == [{"kind": "read_error", "connection": "Conn 1", "detail": "Couldn't connect"}]


def test_first_read_records_what_exists():
    e = env(imported=False)
    observed = {
        "1": {
            "databases": ["analytics_prod", "legacy", "analytics_prod_pr_3"],
            "shares": [seen_share("legacy_share", "legacy", [("role", "finance")])],
        }
    }
    adopted = reconcile.imports([e], observed, claimed_for([e]))
    assert [(a["kind"], a["name"]) for a in adopted] == [("database", "legacy"), ("share", "legacy_share")]
    assert adopted[1]["grants"] == [["role", "finance"]]

    # Two environments on one connection: whose database it is can't be told, so it waits for a person.
    # A share made from one environment's own database is still that environment's.
    envs = [env(1, imported=False), env(2, target="analytics_stage")]
    observed["1"]["shares"].append(seen_share("prod_share", "analytics_prod"))
    adopted = reconcile.imports(envs, observed, claimed_for(envs))
    assert [(a["kind"], a["name"], a["environment_id"]) for a in adopted] == [("share", "prod_share", 1)]


def test_share_settings_follow_motherducks_rules():
    assert reconcile.settings_problem("restricted", "discoverable", "automatic") is None
    assert reconcile.settings_problem("restricted", "hidden", "manual") is None
    assert reconcile.settings_problem("organization", "hidden", "automatic")
    assert reconcile.settings_problem("unrestricted", "discoverable", "automatic")
    assert reconcile.settings_problem("public", "hidden", "automatic")


# The UI, the worker and the scheduler together


def setup_environment(browser):
    response = browser.post("/projects/main/environments", data=ENV, follow_redirects=False)
    assert response.status_code == 303, response.text
    owned = "/prod/owned"
    assert browser.post(f"{owned}/databases", data={"name": "analytics_marts"}).status_code == 200
    share = browser.post(
        f"{owned}/shares",
        data={
            "share_name": "marts",
            "database": "analytics_marts",
            "access": "restricted",
            "visibility": "hidden",
            "update_mode": "automatic",
        },
    )
    assert share.status_code == 200, share.text
    return owned


def test_editing_what_an_environment_owns(admin, sql):
    browser, _ = admin
    owned = setup_environment(browser)
    share_id = sql.execute("select id from environment_shares").fetchone()["id"]

    granted = browser.post(
        f"{owned}/shares/{share_id}/grants", data={"grantee_type": "role", "grantee": "analysts"}
    )
    assert granted.status_code == 200 and "analysts" in granted.text

    bad = browser.post(
        f"{owned}/shares",
        data={
            "share_name": "everyone",
            "database": "analytics_prod",
            "access": "organization",
            "visibility": "hidden",
            "update_mode": "automatic",
        },
    )
    assert bad.status_code == 422 and "always discoverable" in bad.text

    # Without a name of its own, a share of a whole database is named after it.
    unnamed = browser.post(
        f"{owned}/shares",
        data={
            "share_name": "",
            "database": "analytics_prod",
            "access": "restricted",
            "visibility": "hidden",
            "update_mode": "automatic",
        },
    )
    assert unnamed.status_code == 200, unnamed.text
    assert sql.execute(
        "select 1 from environment_shares where name = 'analytics_prod' and database_name = 'analytics_prod'"
    ).fetchone()

    # A share with grants can't stop being restricted until they're gone.
    widen = browser.post(
        f"{owned}/shares/{share_id}",
        data={"access": "organization", "visibility": "discoverable", "update_mode": "automatic"},
    )
    assert widen.status_code == 422 and "Remove them first" in widen.text

    # Removing a database marks it and its shares removed; nothing is deleted until a drop is confirmed.
    db_id = sql.execute("select id from environment_databases").fetchone()["id"]
    removed = browser.post(f"{owned}/databases/{db_id}/remove")
    assert "drop waits for confirmation" in removed.text
    assert (
        sql.execute("select count(*) as n from environment_shares where removed_at is not null").fetchone()[
            "n"
        ]
        == 1
    )
    assert "Restore the database" in browser.post(f"{owned}/shares/{share_id}/restore").text

    page = browser.get("/prod/settings/databases").text
    assert "Owned Databases" in page and "analytics_marts" in page
    protected = browser.post(f"{owned}/databases", data={"name": "my_db"})
    assert "MotherDuck&#39;s default database" in protected.text
    assert (
        sql.execute("select count(*) as n from environment_databases where name = 'my_db'").fetchone()["n"]
        == 0
    )

    actions = [r["action"] for r in sql.execute("select action from audit_log order by id")]
    assert "environment.add_share" in actions and "environment.remove_database" in actions


def test_check_then_apply(admin, sql, worker):
    browser, _ = admin
    owned = setup_environment(browser)
    share_id = sql.execute("select id from environment_shares").fetchone()["id"]
    browser.post(f"{owned}/shares/{share_id}/grants", data={"grantee_type": "role", "grantee": "analysts"})

    observed = {
        "databases": ["analytics_prod", "legacy", "stale_db"],
        "shares": [seen_share("legacy_share", "legacy", [("user", "ada")])],
    }
    ran: list[tuple[str, list[str]]] = []
    worker.read_account = lambda token, work_dir, username=None: observed
    worker.run_statements = lambda token, statements, work_dir: ran.append((token, statements))

    page = browser.get("/projects/main/environments/reconcile")
    assert "Not Checked Yet" in page.text and "Prod writer" in page.text

    assert browser.post("/projects/main/environments/reconcile", follow_redirects=False).status_code == 303
    # A second request while one is under way doesn't queue another.
    busy = browser.post("/projects/main/environments/reconcile", follow_redirects=False)
    assert busy.headers["location"].endswith("notice=busy")
    assert "every 2s" in browser.get("/projects/main/environments/reconcile/plan").text

    assert worker.process_reconcile() == 1
    plan = sql.execute("select * from reconcile_plans").fetchone()
    assert plan["status"] == "ready"
    # The first read recorded what was already there, with its grants, rather than recreating it.
    assert [(i["kind"], i["name"]) for i in plan["imported"]] == [
        ("database", "legacy"),
        ("database", "stale_db"),
        ("share", "legacy_share"),
    ]
    assert sql.execute("select grantee from share_grants where grantee = 'ada'").fetchone()
    assert [o["summary"] for o in plan["operations"]] == [
        "Create database analytics_marts",
        "Create share marts from analytics_marts (restricted, hidden, automatic updates)",
        "Grant read on marts to role analysts",
    ]
    page = browser.get("/projects/main/environments/reconcile").text
    assert "Newly Recorded" in page and "Apply 3 Changes" in page and "every 2s" not in page

    # Mark one of the imported databases removed, so the next plan has a drop that needs confirming.
    stale_id = sql.execute("select id from environment_databases where name = 'stale_db'").fetchone()["id"]
    browser.post(f"{owned}/databases/{stale_id}/remove")
    assert sql.execute("select status from reconcile_plans where id = %s", (plan["id"],)).fetchone()[
        "status"
    ] == ("superseded")
    stale = browser.post(f"/projects/main/environments/reconcile/{plan['id']}/apply", follow_redirects=False)
    assert stale.headers["location"].endswith("notice=stale")

    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc limit 1").fetchone()
    drop = next(o for o in plan["operations"] if o["action"] == "drop_database")
    assert (
        drop["confirm"]
        and "Confirmation Required" in browser.get("/projects/main/environments/reconcile").text
    )

    # Applied without ticking the drop: everything else runs, the drop doesn't.
    browser.post(f"/projects/main/environments/reconcile/{plan['id']}/apply")
    worker.process_reconcile()
    assert [s for _, s in ran] == [
        ['create database if not exists "analytics_marts"'],
        [
            'create share if not exists "marts" from "analytics_marts"'
            " (ACCESS RESTRICTED, VISIBILITY HIDDEN, UPDATE AUTOMATIC)"
        ],
        ['grant read on share "marts" to role "analysts"'],
    ]
    assert {token for token, _ in ran} == {"md_secret_token_abcd"}
    done = sql.execute("select * from reconcile_plans where id = %s", (plan["id"],)).fetchone()
    assert done["status"] == "applied"
    assert [o["outcome"] for o in done["operations"]] == ["done", "done", "done", "skipped"]
    assert sql.execute("select 1 from environment_databases where id = %s", (stale_id,)).fetchone()

    # Ticked, the drop runs, and the removed record goes with it.
    observed["databases"].append("analytics_marts")
    observed["shares"].append(seen_share("marts", "analytics_marts", [("role", "analysts")]))
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc limit 1").fetchone()
    assert [o["action"] for o in plan["operations"]] == ["drop_database"]
    ran.clear()
    browser.post(f"/projects/main/environments/reconcile/{plan['id']}/apply", data={"confirm": "1"})
    worker.process_reconcile()
    assert ran == [("md_secret_token_abcd", ['drop database "stale_db"'])]
    assert not sql.execute("select 1 from environment_databases where id = %s", (stale_id,)).fetchone()

    audit = [
        (r["action"], r["actor_id"])
        for r in sql.execute(
            "select action, actor_id from audit_log where action like 'reconcile.%%' order by id"
        )
    ]
    assert ("reconcile.drop_database", 1) in audit and ("reconcile.grant", 1) in audit
    assert ("reconcile.import_share", 1) in audit


def test_failed_operations_are_reported_and_the_rest_still_run(admin, sql, worker):
    from duckbuild.worker.errors import RunError

    browser, _ = admin
    setup_environment(browser)
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod"],
        "shares": [],
    }

    def run(token, statements, work_dir):
        if "create database" in statements[0]:
            raise RunError("Permission denied")

    worker.run_statements = run
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan_id = sql.execute("select id from reconcile_plans").fetchone()["id"]
    browser.post(f"/projects/main/environments/reconcile/{plan_id}/apply")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    assert plan["status"] == "failed"
    assert [o["outcome"] for o in plan["operations"]] == ["failed", "done"]
    page = browser.get("/projects/main/environments/reconcile").text
    assert "Permission denied" in page and "some operations failed" in page


def test_adopting_what_no_environment_records(admin, sql, worker):
    browser, _ = admin
    setup_environment(browser)
    # Already imported, so what's there is listed for a person rather than recorded automatically.
    sql.execute("update environments set imported_at = now()")
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "analytics_marts", "scratch"],
        "shares": [seen_share("marts", "analytics_marts")],
    }
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    assert [(f["kind"], f["name"]) for f in plan["findings"] if f["kind"] != "relations_unchecked"] == [
        ("unrecorded_database", "scratch")
    ]
    scratch = next(i for i, f in enumerate(plan["findings"]) if f.get("name") == "scratch")
    env_id = sql.execute("select id from environments").fetchone()["id"]
    browser.post(
        f"/projects/main/environments/reconcile/{plan['id']}/adopt",
        data={"finding": str(scratch), "environment_id": str(env_id)},
    )
    assert sql.execute("select 1 from environment_databases where name = 'scratch'").fetchone()
    assert "Recorded for Production" in browser.get("/projects/main/environments/reconcile").text
    assert "The last check found MotherDuck differs" not in browser.get("/environments").text


def test_the_environments_list_says_when_motherduck_differs(admin, sql, worker):
    browser, _ = admin
    setup_environment(browser)
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod"],
        "shares": [],
    }
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    page = browser.get("/environments").text
    assert "The last check found MotherDuck differs: 2 changes planned." in " ".join(page.split())


def test_scheduler_checks_each_project_for_drift(admin, sql, settings):
    browser, _ = admin
    scheduler = Scheduler(settings)
    assert scheduler.check_drift(sql) == 0  # No environment, nothing to read.
    browser.post("/projects/main/environments", data=ENV)
    assert scheduler.check_drift(sql) == 1
    assert scheduler.check_drift(sql) == 0  # Not again until it's due.
    plan = sql.execute("select kind, requested_by from reconcile_plans").fetchone()
    assert plan == {"kind": "drift", "requested_by": None}


# Tables and views the dbt project no longer builds

MANIFEST = {
    "nodes": {
        "model.p.orders": {
            "resource_type": "model",
            "database": "analytics_prod",
            "schema": "main",
            "name": "orders",
        },
        "model.p.big": {
            "resource_type": "model",
            "database": "analytics_prod",
            "schema": "marts",
            "name": "customers_v2",
            "alias": "customers",
        },
        "model.p.tmp": {
            "resource_type": "model",
            "database": "analytics_prod",
            "schema": "staging",
            "name": "tmp",
            "config": {"materialized": "ephemeral"},
        },
        "seed.p.codes": {
            "resource_type": "seed",
            "database": "analytics_prod",
            "schema": "main",
            "name": "codes",
        },
        # Built into a database another environment owns: never looked in.
        "model.p.out": {"resource_type": "model", "database": "ingest", "schema": "main", "name": "out"},
        "test.p.not_null": {
            "resource_type": "test",
            "database": "analytics_prod",
            "schema": "audit",
            "name": "t",
        },
    },
    "sources": {
        "source.p.raw.events": {
            "database": "analytics_prod",
            "schema": "main",
            "name": "events",
            "identifier": "Events",
        }
    },
    "disabled": {"model.p.paused": [{"database": "analytics_prod", "schema": "main", "name": "paused"}]},
}


def test_leftovers_are_what_the_manifest_doesnt_build():
    scope = reconcile.manifest_scope(MANIFEST, {"analytics_prod"})
    # Only the schemas models and seeds build into, in databases the environment owns.
    assert scope["schemas"] == [("analytics_prod", "main"), ("analytics_prod", "marts")]
    present = [
        ["analytics_prod", "main", "orders", "table"],
        ["analytics_prod", "main", "CODES", "table"],
        ["analytics_prod", "main", "events", "table"],
        ["analytics_prod", "main", "paused", "view"],
        ["analytics_prod", "main", "old_orders", "view"],
        ["analytics_prod", "marts", "customers", "table"],
        ["analytics_prod", "marts", "customers_v2", "table"],
    ]
    # Sources and disabled models count as known; names compare without case; an alias is the relation's name.
    assert reconcile.leftovers(scope, present) == [
        ["analytics_prod", "main", "old_orders", "view"],
        ["analytics_prod", "marts", "customers_v2", "table"],
    ]


def test_leftover_drops_need_confirming_and_kept_ones_are_never_offered():
    e = {**env(), "kept_relations": [["analytics_prod", "marts", "customers_v2"]]}
    observed = {
        "1": {"databases": ["analytics_prod"], "shares": []},
        "relations": {
            "1": {
                "run_id": 9,
                "leftover": [
                    ["analytics_prod", "main", "old_orders", "view"],
                    ["analytics_prod", "marts", "customers_v2", "table"],
                ],
                "skipped": [["analytics_raw", "Ingest"]],
            }
        },
    }
    ops, findings, _ = plan_for([e], observed)
    assert [(o["summary"], o["confirm"]) for o in ops] == [("Drop view analytics_prod.main.old_orders", True)]
    assert ops[0]["statements"] == ['drop view if exists "analytics_prod"."main"."old_orders"']
    assert findings == [
        {
            "kind": "relations_unchecked",
            "environment": "Env 1",
            "detail": "Ingest also owns analytics_raw, so its tables weren't compared.",
        }
    ]

    _, findings, _ = plan_for([e], {**observed, "relations": {"1": {"unchecked": "No run yet."}}})
    assert findings == [{"kind": "relations_unchecked", "environment": "Env 1", "detail": "No run yet."}]


def test_checking_finds_leftovers_from_the_latest_run(admin, sql, worker):
    import json

    from duckbuild.worker import artifacts

    browser, _ = admin
    setup_environment(browser)
    sql.execute("update environments set imported_at = now()")
    env_id = sql.execute("select id from environments").fetchone()["id"]
    run_id = sql.execute(
        "insert into runs (environment_id, project_id, trigger, status)"
        " select id, project_id, 'manual', 'success' from environments where id = %s returning id",
        (env_id,),
    ).fetchone()["id"]
    sql.execute("insert into environment_state (environment_id, run_id) values (%s, %s)", (env_id, run_id))
    state = artifacts.run_artifacts_dir(worker.settings.artifacts_dir, run_id)
    state.mkdir(parents=True)
    (state / "manifest.json").write_text(json.dumps(MANIFEST))

    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "analytics_marts"],
        "shares": [seen_share("marts", "analytics_marts")],
    }
    asked = []

    def read_relations(token, schemas, work_dir):
        asked.extend(schemas)
        return [
            ["analytics_prod", "main", "orders", "table"],
            ["analytics_prod", "main", "old_orders", "view"],
            ["analytics_prod", "main", "hand_made", "table"],
        ]

    ran = []
    worker.read_relations = read_relations
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    page = "/projects/main/environments/reconcile"
    browser.post(page)
    worker.process_reconcile()
    assert [list(s) for s in asked] == [["analytics_prod", "main"], ["analytics_prod", "marts"]]
    plan = sql.execute("select * from reconcile_plans").fetchone()
    drops = {o["summary"]: o["id"] for o in plan["operations"] if o["action"] == "drop_relation"}
    assert set(drops) == {
        "Drop table analytics_prod.main.hand_made",
        "Drop view analytics_prod.main.old_orders",
    }
    assert "Leftover Tables and Views" in browser.get(page).text

    # Keeping the hand-made table leaves it alone, now and in later checks.
    browser.post(
        f"{page}/{plan['id']}/keep", data={"operation": drops["Drop table analytics_prod.main.hand_made"]}
    )
    assert sql.execute("select name from kept_relations").fetchone()["name"] == "hand_made"
    browser.post(
        f"{page}/{plan['id']}/apply",
        data={"confirm": [str(i) for i in drops.values()]},
    )
    worker.process_reconcile()
    assert ran == [['drop view if exists "analytics_prod"."main"."old_orders"']]

    browser.post(page)
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc").fetchone()
    assert not [
        o for o in plan["operations"] if o["action"] == "drop_relation" and "hand_made" in o["summary"]
    ]

    # The environment's Databases tab lists what's kept, and stopping keeping it offers the drop again.
    tab = browser.get("/prod/settings/databases").text
    assert "Kept Tables" in tab and "analytics_prod.main.hand_made" in tab
    kept_id = sql.execute("select id from kept_relations").fetchone()["id"]
    browser.post(f"/prod/owned/kept/{kept_id}/remove")
    assert sql.execute("select count(*) as n from kept_relations").fetchone()["n"] == 0
    browser.post(page)
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc").fetchone()
    assert "Drop table analytics_prod.main.hand_made" in [o["summary"] for o in plan["operations"]]


# Shares a dbt environment's runs read by name


def reader(attachments, id=2, connection_id=2):
    e = env(id=id, connection_id=connection_id, target="analytics_dev")
    e["username"] = "dev_sa"
    e["attachments"] = [{"alias": alias, "source": source} for alias, source in attachments]
    return e


def test_a_share_shared_with_the_account_but_not_attached_is_attached():
    e = reader([("ingest", "md:ingest")])
    url = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    ops, findings, _ = plan_for(
        [e],
        {
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev"],
                "shared_with_me": {"ingest": [url]},
            }
        },
    )
    assert [(o["action"], o["statements"]) for o in ops] == [("attach", [f"attach '{url}' as \"ingest\""])]
    assert ops[0]["summary"] == "Attach share ingest, which Env 2's runs read as ingest"
    assert not findings


def test_an_attached_share_needs_nothing():
    e = reader([("ingest", "md:ingest"), ("raw", "md:_share/raw/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11")])
    ops, findings, _ = plan_for(
        [e],
        {
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev", "ingest"],
                "shared_with_me": {},
            }
        },
    )
    assert not ops and not findings


OLD = "md:_share/duckbuild/11111111-1111-4111-8111-111111111111"
NEW = "md:_share/duckbuild/22222222-2222-4222-8222-222222222222"


def kept_history(attached_from=None, offered=(OLD, NEW)):
    """The project's run history, kept by environment 1 on its own account and open to the organization, read by
    environment 2 as another account that once attached an old account's share of the same name."""
    owner = env(
        id=1,
        connection_id=1,
        target="analytics_prod",
        shares=[("duckbuild", "duckbuild", "organization", [])],
    )
    e = reader([("duckbuild", "md:duckbuild")])
    seen = {
        "databases": ["analytics_dev"],
        "shares": [],
        "attached": ["analytics_dev", *(["duckbuild"] if attached_from else [])],
        "attached_urls": {"duckbuild": attached_from} if attached_from else {},
        "shared_with_me": {"duckbuild": list(offered)},
    }
    owner_seen = {
        "databases": ["analytics_prod", "duckbuild"],
        "shares": [{**seen_share("duckbuild", "duckbuild", access="organization"), "url": NEW}],
    }
    return plan_for([owner, e], {"1": owner_seen, "2": seen})


def test_a_kept_share_is_attached_from_its_owner_whatever_else_shares_its_name():
    ops, findings, _ = kept_history()
    assert [(o["action"], o["statements"]) for o in ops] == [("attach", [f"attach '{NEW}' as \"duckbuild\""])]
    assert not findings


def test_a_kept_share_attached_from_elsewhere_is_swapped_once_confirmed():
    ops, findings, _ = kept_history(attached_from=OLD)
    assert [(o["action"], o["statements"]) for o in ops] == [
        ("reattach", ['detach "duckbuild"', f"attach '{NEW}' as \"duckbuild\""])
    ]
    assert ops[0]["confirm"] and ops[0]["was"] == OLD and not findings
    assert ops[0]["summary"] == (
        "Attach share duckbuild from Env 1's account in place of the one attached now, which Env 2's runs read as"
        " duckbuild"
    )
    # Attached from the right one, it needs nothing.
    assert kept_history(attached_from=NEW)[0] == []


def test_two_shares_of_one_name_that_no_environment_keeps_are_reported_not_picked():
    e = reader([("ingest", "md:ingest")])
    ops, findings, _ = plan_for(
        [e],
        {
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev"],
                "shared_with_me": {"ingest": [OLD, NEW]},
            }
        },
    )
    assert not ops
    assert [(f["kind"], f["share"]) for f in findings] == [("ambiguous_share", "ingest")]
    assert "2 shares named ingest are shared with dev_sa" in findings[0]["detail"]


def test_a_share_granted_in_the_same_plan_is_attached_after_the_grant():
    owner = env(
        id=1,
        connection_id=1,
        target="ingest",
        shares=[("ingest", "ingest", "restricted", [["user", "dev_sa"]])],
    )
    e = reader([("ingest", "md:ingest")])
    url = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    ops, _, _ = plan_for(
        [owner, e],
        {
            "1": {"databases": ["ingest"], "shares": [{**seen_share("ingest", "ingest"), "url": url}]},
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev"],
                "shared_with_me": {},
            },
        },
    )
    assert [o["action"] for o in ops] == ["grant", "attach"]
    assert ops[1]["connection_id"] == 2


def test_a_share_created_in_the_same_plan_is_attached_once_it_exists():
    owner = env(
        id=1,
        connection_id=1,
        target="ingest",
        shares=[("ingest", "ingest", "restricted", [["user", "dev_sa"]])],
    )
    e = reader([("ingest", "md:ingest")])
    ops, findings, _ = plan_for(
        [owner, e],
        {
            "1": {"databases": [], "shares": []},
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev"],
                "shared_with_me": {},
            },
        },
    )
    # Its URL comes from the owner when the plan is applied, after the share and its grant are made.
    assert [o["action"] for o in ops] == ["create_database", "create_share", "grant", "attach"]
    attach = ops[-1]
    assert attach["connection_id"] == 2 and attach["url_from"] == {"connection_id": 1, "share": "ingest"}
    assert attach["statements"] == ["attach '<URL of share ingest, once it''s created>' as \"ingest\""]
    assert not [f for f in findings if f["kind"] == "not_attachable"]


def test_a_database_created_in_the_same_plan_on_the_same_account_needs_no_attach():
    """Flights and the environments reading them on one account: the database is read by name, not attached."""
    owner = env(id=1, connection_id=2, target="ingest", shares=[("ingest", "ingest", "restricted", [])])
    e = reader([("ingest", "md:ingest")])
    ops, findings, _ = plan_for(
        [e, owner],
        {
            "2": {
                "databases": [],
                "shares": [],
                "attached": [],
                "shared_with_me": {},
            }
        },
    )
    assert [o["action"] for o in ops] == ["create_database", "create_database", "create_share"]
    assert not [f for f in findings if f["kind"] == "not_attachable"]


def test_a_share_nobody_shared_is_reported():
    e = reader([("ingest", "md:ingest")])
    ops, findings, _ = plan_for(
        [e],
        {
            "2": {
                "databases": ["analytics_dev"],
                "shares": [],
                "attached": ["analytics_dev"],
                "shared_with_me": {},
            }
        },
    )
    assert not ops
    assert findings == [
        {
            "kind": "not_attachable",
            "environment": "Env 2",
            "environment_id": 2,
            "share": "ingest",
            "detail": "Its runs read md:ingest as ingest, but dev_sa has no database or share named ingest,"
            " and none is shared with it.",
        }
    ]


# A blocked run: the part of a plan that fixes one environment


def test_the_fix_is_what_adds_to_the_environment_or_the_shares_it_reads():
    owner = env(
        id=1,
        connection_id=1,
        target="ingest",
        databases=[("old_db", True)],
        shares=[("ingest", "ingest", "restricted", [["user", "dev_sa"], ["role", "analysts"]])],
    )
    e = reader([("ingest", "md:ingest")])
    other = env(id=3, connection_id=3, target="analytics_other")
    observed = {
        "1": {"databases": ["ingest", "old_db"], "shares": []},
        "2": {"databases": [], "shares": [], "attached": [], "shared_with_me": {}},
        "3": {"databases": [], "shares": []},
    }
    ops, findings, _ = plan_for([owner, e, other], observed)
    fix = reconcile.fix({"operations": ops, "findings": findings}, e)
    assert [o["summary"] for o in fix["operations"]] == [
        "Create database analytics_dev",
        "Create share ingest from ingest (restricted, hidden, automatic updates)",
        "Grant read on ingest to role analysts",
        "Grant read on ingest to user dev_sa",
        "Attach share ingest, which Env 2's runs read as ingest",
    ]
    # Never a drop, and nothing for an environment that isn't blocked. The share is attached once the plan has
    # created it, so nothing stands in the way.
    assert "Drop database old_db" in [o["summary"] for o in ops]
    assert findings == [] and fix["findings"] == []


def test_a_share_nobody_can_grant_here_is_shown_as_the_reason():
    e = reader([("ingest", "md:ingest")])
    observed = {"2": {"databases": ["analytics_dev"], "shares": [], "attached": [], "shared_with_me": {}}}
    ops, findings, _ = plan_for([e], observed)
    fix = reconcile.fix({"operations": ops, "findings": findings}, e)
    assert fix["operations"] == [] and [f["share"] for f in fix["findings"]] == ["ingest"]


def test_a_blocked_run_offers_its_fix_then_runs_again(admin, sql, worker):
    from duckbuild.worker.errors import Blocked

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    env_id = sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]
    sql.execute(
        "insert into environment_sources (environment_id, position, reads, alias, source)"
        " values (%s, 9, 'database', 'ingest', 'md:ingest')",
        (env_id,),
    )
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    url = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    state = {"attached": []}

    def prepare(token, target_database, attachments, work_dir):
        if "ingest" not in state["attached"]:
            raise Blocked(
                "The MotherDuck account has no database or share named ingest (attached as ingest)."
            )
        return []

    ran = []
    worker.prepare_account = prepare
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod"],
        "shares": [],
        "attached": state["attached"],
        "shared_with_me": {"ingest": [url]},
    }
    worker.run_statements = lambda token, statements, work_dir: (
        ran.append(statements) or state["attached"].append("ingest")
    )

    run_path = browser.post(f"/jobs/{job_id}/run", follow_redirects=False).headers["location"]
    run_id = int(run_path.rsplit("/", 1)[1])
    assert worker.run_once()
    run = sql.execute("select status::text as status, error from runs where id = %s", (run_id,)).fetchone()
    assert run["status"] == "blocked" and "named ingest" in run["error"]
    # dbt never started, so no step ran.
    assert {s["status"] for s in sql.execute("select status::text as status from run_steps")} == {"skipped"}

    page = browser.get(run_path).text
    assert "Blocked" in page and "Blocking Issues" in page
    assert "Attach share ingest, which Production&#39;s runs read as ingest" in page
    assert "Apply and Run Again" in page and "every 2s" not in page

    # The plan shows on the reconcile page too, as read for this run.
    assert (
        f'for blocked <a href="/main/runs/{run_id}">run #{run_id}</a>'
        in browser.get("/projects/main/environments/reconcile").text
    )

    browser.post(f"{run_path}/fix")
    assert "Applying" in browser.get(run_path).text
    assert worker.process_reconcile() == 1
    assert ran == [[f"attach '{url}' as \"ingest\""]]
    plan = sql.execute("select status, rerun_id from reconcile_plans").fetchone()
    assert plan["status"] == "applied" and plan["rerun_id"]
    rerun = sql.execute(
        "select status::text as status, trigger, job_id from runs where id = %s", (plan["rerun_id"],)
    ).fetchone()
    assert rerun == {"status": "queued", "trigger": "manual", "job_id": job_id}

    # The page that watched the fix goes to the new run.
    poll = browser.get(f"{run_path}/fix", headers={"HX-Request": "true"})
    assert poll.headers["HX-Redirect"] == f"/main/runs/{plan['rerun_id']}"
    assert "reconcile.apply" in [r["action"] for r in sql.execute("select action from audit_log")]


def test_operators_can_fix_a_blocked_run_but_only_what_adds(admin, app, sql, worker):
    from duckbuild.worker.errors import Blocked
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/owned/databases", data={"name": "stale_db"})
    stale_id = sql.execute("select id from environment_databases where name = 'stale_db'").fetchone()["id"]
    browser.post(f"/prod/owned/databases/{stale_id}/remove")
    env_id = sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]
    sql.execute(
        "insert into environment_sources (environment_id, position, reads, alias, source)"
        " values (%s, 9, 'database', 'ingest', 'md:ingest')",
        (env_id,),
    )

    def prepare(*args):
        raise Blocked("missing ingest")

    ran = []
    worker.prepare_account = prepare
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "stale_db"],
        "shares": [],
        "attached": [],
        "shared_with_me": {"ingest": ["md:_share/ingest/x"]},
    }
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    run_path = browser.post(f"/jobs/{job_id}/run", follow_redirects=False).headers["location"]
    worker.run_once()

    operator = make_viewer(app, browser, role="operator")
    page = operator.get(run_path).text
    assert (
        "Apply and Run Again" in page and "See the Whole Plan" not in page
    )  # The plan's page is for admins.
    assert "stale_db" not in page
    operator.post(f"{run_path}/fix")
    worker.process_reconcile()
    assert ran == [["attach 'md:_share/ingest/x' as \"ingest\""]]  # The drop wasn't applied.


def test_applying_attaches_a_share_by_the_url_its_owner_has_once_it_exists(admin, sql, worker):
    browser, _ = admin
    setup_environment(browser)
    worker.read_account = lambda token, work_dir, username=None: {"databases": [], "shares": []}
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc limit 1").fetchone()
    connection_id = sql.execute("select id from connections").fetchone()["id"]
    env_id = sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]
    attach = {
        "id": 1,
        "action": "attach",
        "environment_id": env_id,
        "environment": "Prod",
        "connection_id": connection_id,
        "connection": "Prod writer",
        "summary": "Attach share ingest, which Prod's runs read as ingest",
        "statements": ["attach '<URL of share ingest, once it''s created>' as \"ingest\""],
        "url_from": {"connection_id": connection_id, "share": "ingest"},
        "share": "ingest",
        "selected": True,
    }
    url = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    ran: list[list[str]] = []
    asked: list[str] = []
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    worker.share_url = lambda token, name, work_dir: asked.append(name) or url
    worker.apply_plan(sql, {**plan, "operations": [dict(attach)], "applied_by": None})
    assert asked == ["ingest"] and ran == [[f"attach '{url}' as \"ingest\""]]
    audit = sql.execute(
        "select detail from audit_log where action = 'reconcile.attach' order by id desc limit 1"
    ).fetchone()
    assert audit["detail"]["sql"] == [f"attach '{url}' as \"ingest\""]

    # A share that wasn't made, say because creating it failed, fails the attach with the reason.
    worker.share_url = lambda token, name, work_dir: None
    worker.apply_plan(sql, {**plan, "operations": [dict(attach)], "applied_by": None})
    done = sql.execute(
        "select operations, status from reconcile_plans where id = %s", (plan["id"],)
    ).fetchone()
    assert done["status"] == "failed" and "Did creating it fail?" in done["operations"][0]["error"]


def test_a_revoke_or_a_replace_can_be_kept_and_recorded_instead():
    e = env(shares=[("marts", "analytics_prod", "restricted", [["role", "analysts"]])])
    e["shares"][0]["visibility"] = "discoverable"
    observed = {
        "databases": ["analytics_prod"],
        "shares": [seen_share("marts", "analytics_prod", [("role", "analysts"), ("user", "ada")])],
    }
    ops, _, _ = plan_for([e], {"1": observed})
    replace, revoke = ops
    assert replace["keepable"] and replace["settings"]["visibility"] == "hidden"
    assert (
        revoke["action"],
        revoke["share_id"],
        revoke["grantee_type"],
        revoke["grantee"],
        revoke["keepable"],
    ) == (
        "revoke",
        200,
        "user",
        "ada",
        True,
    )
    # A share with recorded grants can't keep settings MotherDuck has made unrestricted, and a kept share's
    # settings are Duckbuild's.
    observed["shares"][0]["access"] = "organization"
    assert not plan_for([e], {"1": observed})[0][0]["keepable"]
    e["shares"][0]["managed"] = True
    e["shares"][0]["derived"] = []
    observed["shares"][0]["access"] = "restricted"
    assert not plan_for([e], {"1": observed})[0][0]["keepable"]


def test_keeping_a_grant_or_share_settings_records_them(admin, sql, worker):
    browser, _ = admin
    owned = setup_environment(browser)
    sql.execute("update environments set imported_at = now()")
    share_id = sql.execute("select id from environment_shares").fetchone()["id"]
    browser.post(f"{owned}/shares/{share_id}/grants", data={"grantee_type": "role", "grantee": "analysts"})
    seen = seen_share("marts", "analytics_marts", [("role", "analysts"), ("user", "ada")])
    seen["visibility"] = "discoverable"
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "analytics_marts"],
        "shares": [seen],
    }
    ran = []
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    page = "/projects/main/environments/reconcile"
    browser.post(page)
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    by_action = {o["action"]: o["id"] for o in plan["operations"]}
    assert set(by_action) == {"replace_share", "revoke"}
    assert "Apply 1 Change" in browser.get(page).text

    browser.post(f"{page}/{plan['id']}/keep", data={"operation": by_action["revoke"]})
    browser.post(f"{page}/{plan['id']}/keep", data={"operation": by_action["replace_share"]})
    assert sql.execute("select 1 from share_grants where grantee = 'ada'").fetchone()
    assert sql.execute("select visibility from environment_shares").fetchone()["visibility"] == "discoverable"
    text = browser.get(page).text
    assert "Apply the Ticked Ones" in text and text.count("Kept") >= 2
    actions = {r["action"] for r in sql.execute("select action from audit_log")}
    assert {"reconcile.keep_grant", "reconcile.keep_share_settings"} <= actions

    browser.post(f"{page}/{plan['id']}/apply", data={"confirm": [str(by_action["replace_share"])]})
    worker.process_reconcile()
    assert ran == []
    browser.post(page)
    worker.process_reconcile()
    assert (
        sql.execute("select operations from reconcile_plans order by id desc").fetchone()["operations"] == []
    )


def test_a_replace_restates_the_grants_it_drops():
    e = env(shares=[("marts", "analytics_prod", "restricted", [["role", "analysts"], ["user", "ada"]])])
    e["shares"][0]["visibility"] = "discoverable"
    observed = {
        "databases": ["analytics_prod"],
        "shares": [seen_share("marts", "analytics_prod", [("role", "analysts"), ("user", "mallory")])],
    }
    ops, _, _ = plan_for([e], {"1": observed})
    replace = ops[0]
    assert replace["action"] == "replace_share"
    assert replace["statements"][1:] == [
        'grant read on share "marts" to role "analysts"',
        'grant read on share "marts" to user "ada"',
    ]
    assert [o["summary"] for o in ops[1:]] == [
        "Grant read on marts to user ada",
        "Revoke read on marts from user mallory",
    ]


def test_a_replaced_shares_revokes_are_done_and_its_url_recorded(admin, sql, worker):
    browser, _ = admin
    owned = setup_environment(browser)
    sql.execute("update environments set imported_at = now()")
    share_id = sql.execute("select id from environment_shares").fetchone()["id"]
    browser.post(f"{owned}/shares/{share_id}/grants", data={"grantee_type": "role", "grantee": "analysts"})
    seen = seen_share("marts", "analytics_marts", [("role", "analysts"), ("user", "ada"), ("user", "bob")])
    seen["visibility"] = "discoverable"
    worker.read_account = lambda token, work_dir, username=None: {
        "databases": ["analytics_prod", "analytics_marts"],
        "shares": [seen],
    }
    ran = []
    worker.run_statements = lambda token, statements, work_dir: ran.append(statements)
    worker.share_url = lambda token, name, work_dir: "md:_share/marts/new"
    page = "/projects/main/environments/reconcile"
    browser.post(page)
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    ids = {o["summary"]: o["id"] for o in plan["operations"]}
    # Keeping ada's grant adds it to what the replace grants again.
    browser.post(f"{page}/{plan['id']}/keep", data={"operation": ids["Revoke read on marts from user ada"]})
    replace = next(o for o in ids if o.startswith("Replace"))
    browser.post(f"{page}/{plan['id']}/apply", data={"confirm": [str(ids[replace])]})
    worker.process_reconcile()
    assert ran == [
        [
            'create or replace share "marts" from "analytics_marts"'
            " (ACCESS RESTRICTED, VISIBILITY HIDDEN, UPDATE AUTOMATIC)",
            'grant read on share "marts" to role "analysts"',
            'grant read on share "marts" to user "ada"',
        ]
    ]
    done = sql.execute("select * from reconcile_plans").fetchone()
    assert [(o["summary"], o["outcome"]) for o in done["operations"]] == [
        (replace, "done"),
        ("Revoke read on marts from user ada", "skipped"),
        ("Revoke read on marts from user bob", "done"),
    ]
    assert sql.execute("select url from environment_shares").fetchone()["url"] == "md:_share/marts/new"


def test_a_replace_of_access_or_visibility_points_to_motherducks_alter_page():
    e = env(shares=[("marts", "analytics_prod")])
    e["shares"][0]["visibility"] = "discoverable"
    seen = seen_share("marts", "analytics_prod")
    seen["url"] = "md:_share/marts/c3e97449-f342-4e53-a808-daf106fa4256"
    ops, _, _ = plan_for([e], {"1": {"databases": ["analytics_prod"], "shares": [seen]}})
    assert (
        ops[0]["alter_url"] == "https://app.motherduck.com/shares/c3e97449-f342-4e53-a808-daf106fa4256/alter"
    )
    # Nothing but a replace changes its update mode.
    e["shares"][0]["update_mode"] = "manual"
    ops, _, _ = plan_for([e], {"1": {"databases": ["analytics_prod"], "shares": [seen]}})
    assert ops[0]["alter_url"] is None
    assert reconcile.alter_url(None) is None and reconcile.alter_url("md:_share/marts/nope") is None
