"""Environments whose flights hold raw data, and the ones that read it."""

from duckbuild import ingest
from duckbuild.worker import profiles
from tests.test_environments import ENV, reads
from tests.test_reconcile import seen_share

FLIGHTS = {
    "name": "Ingest",
    "slug": "ingest",
    "ref_kind": "branch",
    "ref_name": "main",
    "connection_id": "2",
    "raw_database": "ingest",
    "source_name": "",
}


def add_connection(browser, name="Flights", account="flights_sa"):
    browser.post(
        "/admin/connections",
        data={"name": name, "username": account, "token": f"md_{account}_token_wxyz"},
    )


def env_row(sql, slug, project="main"):
    return sql.execute(
        "select e.* from environments e join projects p on p.id = e.project_id where p.slug = %s and e.slug = %s",
        (project, slug),
    ).fetchone()


def reading(sql, *slugs, project="main"):
    """The form's source database rows for these flights environments, named as the form names them."""
    return reads(*(str(env_row(sql, slug, project)["id"]) for slug in slugs or ("ingest",)))


def test_an_environment_with_flights_holds_raw_data_and_keeps_a_share(admin, sql):
    browser, _ = admin
    add_connection(browser)
    created = browser.post("/projects/main/environments", data=FLIGHTS, follow_redirects=False)
    assert created.status_code == 303, created.text

    flights = env_row(sql, "ingest")
    # No dbt settings, and the sources' name defaults to the database's.
    assert (flights["kind"], flights["dbt_target"], flights["source_name"]) == ("deployed", None, "ingest")
    share = sql.execute(
        "select name, database_name, managed, access, visibility from environment_shares"
    ).fetchone()
    # Discoverable, so developers find it where they attach shares.
    assert share == {
        "name": "ingest",
        "database_name": "ingest",
        "managed": True,
        "access": "restricted",
        "visibility": "discoverable",
    }

    page = browser.get("/ingest").text
    # It has jobs that deploy its flights, and none that run dbt, which has nowhere to build.
    assert "New Job" in page and "Run Command" not in page
    refused = browser.post("/ingest/jobs", data={"name": "Build", "steps": ["build"], "enabled": "on"})
    assert refused.status_code == 422 and "Ingest has no target database" in refused.text
    ship = {"name": "Deploy", "steps": ["deploy flights"], "enabled": "on", "on_merges_and_releases": "on"}
    assert browser.post("/ingest/jobs", data=ship, follow_redirects=False).status_code == 303
    browser.post("/projects/main/environments", data=ENV)
    assert "Production has no raw database" in browser.post("/prod/jobs", data=ship).text

    # Duckbuild keeps the share, so it can't be removed or changed by hand. People can still be granted.
    owned = "/ingest/owned"
    assert "keeps this share" in browser.post(f"{owned}/shares/{1}/remove").text
    assert (
        browser.post(
            f"{owned}/shares/1/grants", data={"grantee_type": "role", "grantee": "analysts"}
        ).status_code
        == 200
    )

    # Moving it to another database keeps a share of that one, and the old share's drop waits for a person.
    browser.post("/ingest", data={**FLIGHTS, "raw_database": "raw"})
    shares = sql.execute(
        "select name, removed_at is not null as removed from environment_shares order by id"
    ).fetchall()
    assert shares == [{"name": "ingest", "removed": True}, {"name": "raw", "removed": False}]


def test_a_dbt_environment_reads_the_projects_flights_environment(admin, sql):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    # With one flights environment in the project, a new dbt environment starts reading it.
    ingest_id = env_row(sql, "ingest")["id"]
    assert (
        f'<option value="{ingest_id}" selected>Ingest (ingest)</option>'
        in browser.get("/projects/main/environments/new").text
    )
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    prod = env_row(sql, "prod")

    assert ingest.run_attachments(sql, prod) == [
        {"alias": "ingest", "source": "md:ingest", "read_only": True}
    ]
    profile = profiles.render("analytics", {**prod, "dbt_target": "prod"}, ingest.run_attachments(sql, prod))
    assert "- path: md:ingest\n        alias: ingest\n        read_only: true" in profile

    flights = ingest.flights_environment(sql, env_row(sql, "ingest")["id"])
    assert ingest.derived_grants(sql, flights) == [
        {"grantee_type": "user", "grantee": "prod_sa", "environments": ["Production"], "connection_ids": [1]}
    ]
    assert "prod_sa" in browser.get("/ingest/settings/databases").text

    # The alias belongs to the raw data, so a database can't also be attached under it.
    clash = browser.post("/prod", data={**ENV, **reads(str(ingest_id), ("database", "md:other", "ingest"))})
    assert clash.status_code == 422 and "two source databases called ingest" in clash.text

    # Taking the row away removes the attachment and the grant.
    browser.post("/prod", data={**ENV, **reads()})
    prod = env_row(sql, "prod")
    assert ingest.run_attachments(sql, prod) == []
    assert ingest.derived_grants(sql, flights) == []


def test_reconcile_shares_raw_data_with_its_readers(admin, sql, worker):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))

    accounts = {
        # A hand-built ingest share: hidden, granted to a person. The first read keeps the grant, and the plan
        # makes it discoverable, as Duckbuild keeps it.
        "md_flights_sa_token_wxyz": {
            "databases": ["ingest"],
            "shares": [{**seen_share("ingest", "ingest", [("user", "ada")]), "visibility": "hidden"}],
        },
        "md_secret_token_abcd": {"databases": ["analytics_prod"], "shares": []},
    }
    ran = []
    worker.read_account = lambda token, work_dir, username=None: accounts[token]
    worker.run_statements = lambda token, statements, work_dir: ran.append((token, statements))
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    assert [o["summary"] for o in plan["operations"]] == [
        "Replace share ingest: visibility hidden → discoverable",
        "Grant read on ingest to user prod_sa",
    ]
    assert {i["kind"] for i in plan["imported"]} == {"grant"}
    share = sql.execute("select visibility from environment_shares where managed").fetchone()
    assert share["visibility"] == "discoverable"

    browser.post(f"/projects/main/environments/reconcile/{plan['id']}/apply")
    worker.process_reconcile()
    # The grant runs as the account that owns the share.
    assert ran == [("md_flights_sa_token_wxyz", ['grant read on share "ingest" to user "prod_sa"'])]


def test_projects_can_share_a_connection_and_a_database_for_flights(admin, sql):
    browser, _ = admin
    add_connection(browser)
    browser.post(
        "/admin/projects",
        data={
            "name": "Marketing",
            "slug": "marketing",
            "repo_url": "https://example.com/m.git",
            "dbt_project_dir": ".",
        },
    )
    add_connection(browser, "Marketing prod", "marketing_sa")

    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    # Marketing runs its own flights as the same connection into the same database, and reads from them.
    shared = browser.post(
        "/projects/marketing/environments",
        data={**FLIGHTS, "name": "Marketing ingest"},
        follow_redirects=False,
    )
    assert shared.status_code == 303, shared.text
    browser.post(
        "/projects/marketing/environments",
        data={
            **ENV,
            **reading(sql, project="marketing"),
            "slug": "mprod",
            "name": "Marketing prod",
            "connection_id": "3",
        },
    )

    # One database, one share: its grants cover the readers of both projects.
    flights = ingest.flights_environment(sql, env_row(sql, "ingest")["id"])
    assert sorted(g["grantee"] for g in ingest.derived_grants(sql, flights)) == ["marketing_sa", "prod_sa"]

    # A dbt environment can also read another project's flights environment.
    marketing_ingest = env_row(sql, "ingest", "marketing")["id"]
    browser.post("/prod", data={**ENV, **reads(str(marketing_ingest))})
    assert [f["id"] for f in ingest.all_read(sql, env_row(sql, "prod"))] == [marketing_ingest]

    # Or several at once, each attached under its own name.
    sql.execute("update environments set source_name = 'marketing' where id = %s", (marketing_ingest,))
    browser.post("/prod", data={**ENV, **reads(str(env_row(sql, "ingest")["id"]), str(marketing_ingest))})
    prod = env_row(sql, "prod")
    assert [a["alias"] for a in ingest.run_attachments(sql, prod)] == ["ingest", "marketing"]
    assert "prod_sa" in [g["grantee"] for g in ingest.derived_grants(sql, flights)]


def test_a_reader_in_a_role_the_share_is_granted_to_needs_no_grant_of_its_own(admin, sql, worker):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    add_connection(browser, "Dev", "dev_sa")
    created = browser.post(
        "/projects/main/environments",
        data={**ENV, **reading(sql), "slug": "dev", "name": "Dev", "dbt_target": "dev", "connection_id": "3"},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text

    # The share is granted to a builder role that prod_sa is in; dev_sa isn't in it, and prod_sa also has an
    # old grant of its own.
    accounts = {
        "md_flights_sa_token_wxyz": {
            "databases": ["ingest"],
            "shares": [
                {
                    **seen_share("ingest", "ingest", [("role", "builder"), ("user", "prod_sa")]),
                    "visibility": "discoverable",
                }
            ],
            "roles": [],
        },
        "md_secret_token_abcd": {"databases": ["analytics_prod"], "shares": [], "roles": ["builder"]},
        "md_dev_sa_token_wxyz": {"databases": ["analytics_prod"], "shares": [], "roles": []},
    }
    asked = []

    def read(token, work_dir, username=None):
        asked.append(username)
        return accounts[token]

    worker.read_account = read
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans").fetchone()
    # Only dev_sa needs a grant. prod_sa reads through builder, and its own old grant is left alone.
    assert [o["summary"] for o in plan["operations"]] == ["Grant read on ingest to user dev_sa"]
    assert {"flights_sa", "prod_sa", "dev_sa"} <= set(asked)
    # The builder grant was recorded as made by hand; prod_sa's own grant wasn't, since it's a reader's.
    assert [r["grantee"] for r in sql.execute("select grantee from share_grants")] == ["builder"]
    assert "through role builder" in browser.get("/ingest/settings/databases").text
