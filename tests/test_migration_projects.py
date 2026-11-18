from importlib import resources

from psycopg.rows import dict_row

from duck_wrangler.db import Conn


def test_existing_install_becomes_one_project_with_a_connection_per_environment(postgresql):
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duck_wrangler.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    before = [f for f in files if f.name < "0015"]
    last = next(f for f in files if f.name.startswith("0015"))
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in before:
            conn.execute(f.read_bytes())
        conn.execute(
            "update instance set repo_url = 'https://github.com/acme/a.git', dbt_project_dir = 'dbt'"
        )
        row = conn.execute(
            "insert into secrets (purpose, sealed, hint) values ('t', 'x', 'abcd') returning id"
        ).fetchone()
        assert row is not None
        secret = row["id"]
        for slug, token in (("prod", secret), ("stage", None)):
            conn.execute(
                "insert into environments (slug, name, service_account, token_secret_id, ref_name,"
                " target_database, dbt_target) values (%s, %s, 'sa', %s, 'main', 'db', 't')",
                (slug, slug, token),
            )
        conn.execute(
            "insert into pull_requests (number, title, url, head_sha, state) values (7, 't', 'u', 's', 'open')"
        )
        conn.execute("insert into runs (environment_id, trigger, pr_number) values (1, 'ci', 7)")
        conn.execute(
            "insert into pull_request_databases (pr_number, environment_id, name) values (7, 1, 'db_pr_7')"
        )

        conn.execute(last.read_bytes())

        project = conn.execute("select slug, repo_url, dbt_project_dir from projects").fetchone()
        assert project == {
            "slug": "default",
            "repo_url": "https://github.com/acme/a.git",
            "dbt_project_dir": "dbt",
        }
        envs = conn.execute(
            "select e.slug, c.name, c.service_account, c.token_secret_id from environments e"
            " join connections c on c.id = e.connection_id order by e.id"
        ).fetchall()
        assert [(e["slug"], e["name"], e["service_account"]) for e in envs] == [
            ("prod", "sa", "sa"),
            ("stage", "sa 2", "sa"),
        ]
        assert envs[0]["token_secret_id"] == secret and envs[1]["token_secret_id"] is None
        assert conn.execute("select project_id from runs").fetchone()["project_id"] == 1
        assert conn.execute("select project_id from pull_request_databases").fetchone()["project_id"] == 1
        # Deleting the pull request clears the run's link to it, not its project.
        conn.execute("delete from pull_requests")
        assert conn.execute("select pr_number, project_id from runs").fetchone() == {
            "pr_number": None,
            "project_id": 1,
        }


def test_a_fresh_install_has_no_project(sql):
    assert sql.execute("select count(*) as n from projects").fetchone()["n"] == 0
