from importlib import resources

from psycopg.rows import dict_row

from duckbuild.db import Conn


def test_existing_install_becomes_one_project_with_a_connection_per_environment(postgresql):
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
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


def test_cleanups_and_docs_refreshes_become_tasks_and_keep_their_logs(postgresql):
    """Pull request cleanups and jobless parses move out of the runs into tasks, numbered from 1. Runs keep their
    numbers, and a run whose job was deleted stays a run."""
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0059":
                conn.execute(f.read_bytes())
        conn.execute(
            "insert into projects (slug, name, repo_url) values ('p', 'P', 'https://github.com/a/b.git')"
        )
        conn.execute("insert into connections (name, service_account) values ('c', 'sa')")
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, ref_name, target_database, dbt_target)"
            " values (1, 1, 'prod', 'Prod', 'main', 'db', 't')"
        )
        conn.execute(
            "insert into pull_requests (project_id, number, title, url, head_sha, state)"
            " values (1, 7, 't', 'u', 's', 'closed')"
        )
        conn.execute("insert into jobs (environment_id, name, steps) values (1, 'Nightly', '{build}')")

        def run(job, kind, trigger, pr, steps):
            row = conn.execute(
                "insert into runs (environment_id, project_id, job_id, kind, trigger, pr_number, status)"
                " values (1, 1, %s, %s, %s, %s, 'success') returning id",
                (job, kind, trigger, pr),
            ).fetchone()
            assert row is not None
            for i, args in enumerate(steps, start=1):
                conn.execute(
                    "insert into run_steps (run_id, position, args) values (%s, %s, %s)", (row["id"], i, args)
                )
            conn.execute(
                "insert into run_logs (run_id, seq, line) values (%s, 1, %s)", (row["id"], f"run {row['id']}")
            )
            return row["id"]

        build = run(1, "dbt", "schedule", None, [["deps"], ["build"]])
        refresh = run(None, "dbt", "git", None, [["deps"], ["parse"]])
        orphan = run(None, "dbt", "manual", None, [["deps"], ["build"]])  # Its job was deleted.
        cleanup = run(None, "cleanup", "ci", 7, [])
        rebuild = run(None, "dbt", "manual", None, [["parse"]])
        conn.execute("insert into docs_sites (environment_id, build, run_id) values (1, 'b', %s)", (rebuild,))

        conn.execute(next(f for f in files if f.name.startswith("0059")).read_bytes())

        assert [r["id"] for r in conn.execute("select id from runs order by id")] == [build, orphan]
        moved = conn.execute("select id, kind, trigger, pr_number from tasks order by id").fetchall()
        assert [(t["id"], t["kind"], t["trigger"], t["pr_number"]) for t in moved] == [
            (1, "docs", "git", None),
            (2, "cleanup", "ci", 7),
            (3, "docs", "manual", None),
        ]
        logs = conn.execute("select task_id, line from task_logs order by task_id").fetchall()
        assert [(r["task_id"], r["line"]) for r in logs] == [
            (1, f"run {refresh}"),
            (2, f"run {cleanup}"),
            (3, f"run {rebuild}"),
        ]
        site = conn.execute("select run_id, task_id from docs_sites").fetchone()
        assert site == {"run_id": None, "task_id": 3}
        assert "from_run_id" not in {
            r["column_name"]
            for r in conn.execute(
                "select column_name from information_schema.columns where table_name = 'tasks'"
            )
        }


def test_a_local_environments_fixed_targets_become_rows(postgresql):
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0073":
                conn.execute(f.read_bytes())
        conn.execute(
            "insert into projects (slug, name, repo_url, dbt_profile) values ('main', 'Main', 'r', 'analytics')"
        )
        conn.execute("insert into connections (name, service_account) values ('c', 'sa')")
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, target_database, source_name)"
            " select p.id, c.id, 'ingest', 'Ingest', 'flights', 'release', 'ingest', 'ingest' from projects p, connections c"
        )
        for slug, md, default, nothing in (("both", "md", "file", False), ("file", None, "file", True)):
            conn.execute(
                "insert into environments (project_id, slug, name, kind, ref_kind, target_database, dbt_schema, dbt_version,"
                " md_target, file_target, default_target, reads_nothing, reads_from_id)"
                " select p.id, %s, %s, 'local', 'release', 'dbt_dev', 'dev', '2.0.0', %s, 'local', %s, %s, e.id"
                " from projects p, environments e where e.slug = 'ingest'",
                (slug, slug, md, default, nothing),
            )
        conn.execute(
            "insert into environment_attachments (environment_id, alias, source)"
            " select id, 'lookups', 'md:lookups' from environments where slug = 'file'"
        )
        for f in files:
            if "0073" <= f.name < "0077":
                with conn.transaction():
                    conn.execute(f.read_bytes())
        rows = conn.execute(
            "select e.slug, e.profile_name, t.name, t.builds_into, t.database, t.schema, t.is_default, s.reads,"
            " s.reads_from_id is not null as chosen, s.alias from environments e"
            " join environment_targets t on t.environment_id = e.id"
            " left join environment_target_sources s on s.target_id = t.id order by e.slug, t.position, s.position"
        ).fetchall()
    assert [tuple(r.values()) for r in rows] == [
        ("both", "analytics", "md", "motherduck", "dbt_dev", "dev", False, "flights", True, None),
        ("both", "analytics", "local", "file", "dbt_dev", "dev", True, "flights", True, None),
        ("file", "analytics", "local", "file", "dbt_dev", "dev", True, "database", False, "lookups"),
    ]


def test_a_dbt_environments_raw_data_and_attachments_become_one_list(postgresql):
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0081":
                conn.execute(f.read_bytes())
        conn.execute("insert into projects (slug, name, repo_url) values ('main', 'Main', 'r')")
        conn.execute("insert into connections (name, service_account) values ('c', 'sa')")
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, target_database,"
            " source_name) select p.id, c.id, 'ingest', 'Ingest', 'flights', 'release', 'ingest', 'ingest'"
            " from projects p, connections c"
        )
        # Follows the project's only flights environment, names it, and reads nothing.
        for slug, named, nothing in (
            ("follows", False, False),
            ("named", True, False),
            ("none", False, True),
        ):
            conn.execute(
                "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, target_database,"
                " dbt_target, reads_from_id, reads_nothing)"
                " select p.id, c.id, %s, %s, 'dbt', 'release', %s, 'prod',"
                " case when %s then (select id from environments where slug = 'ingest') end, %s"
                " from projects p, connections c",
                (slug, slug, f"db_{slug}", named, nothing),
            )
        conn.execute(
            "insert into environment_attachments (environment_id, alias, source)"
            " select id, a, 'md:' || a from environments, (values ('lookups'), ('geo')) v(a)"
            " where slug in ('named', 'none')"
        )
        # A local target that followed the project's flights environment.
        conn.execute(
            "insert into environments (project_id, slug, name, kind, ref_kind) select id, 'local', 'Local', 'local',"
            " 'release' from projects"
        )
        conn.execute(
            "insert into environment_targets (environment_id, position, name, builds_into, database, is_default)"
            " select id, 0, 'md', 'motherduck', 'dbt_dev', true from environments where slug = 'local'"
        )
        conn.execute(
            "insert into environment_target_sources (target_id, position, reads) select id, 0, 'flights'"
            " from environment_targets"
        )
        for f in files:
            if "0081" <= f.name < "0082":
                with conn.transaction():
                    conn.execute(f.read_bytes())
        ingest = conn.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
        rows = conn.execute(
            "select e.slug, s.reads, s.reads_from_id, s.alias from environment_sources s"
            " join environments e on e.id = s.environment_id order by e.slug, s.position"
        ).fetchall()
        local = conn.execute("select reads, reads_from_id from environment_target_sources").fetchall()
    assert [tuple(r.values()) for r in rows] == [
        ("follows", "flights", ingest, None),
        ("named", "flights", ingest, None),
        ("named", "database", None, "geo"),
        ("named", "database", None, "lookups"),
        ("none", "database", None, "geo"),
        ("none", "database", None, "lookups"),
    ]
    assert [tuple(r.values()) for r in local] == [("flights", ingest)]
