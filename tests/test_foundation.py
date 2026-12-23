import subprocess
import sys
from pathlib import Path

import psycopg

from duckbuild import db, sealing

ROOT = Path(__file__).resolve().parent.parent


def test_migrations_apply_once(database_url):
    assert db.migrate(database_url) == []
    with psycopg.connect(database_url) as conn:
        row = conn.execute("select name, sign_in_method from instance").fetchone()
    assert row is not None
    name, method = row
    assert (name, method) == ("Duckbuild", "passkeys")


def check_migrations(root: Path = ROOT) -> str:
    """What bin/check-migrations finds wrong, as the publish workflow runs it before building an image."""
    command = [sys.executable, str(ROOT / "bin/check-migrations"), str(root)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert (result.returncode == 0) == (not result.stderr), result.stderr
    return result.stderr


def test_the_migrations_can_be_published():
    assert check_migrations() == ""


def test_misnumbered_and_renamed_migrations_arent_published(tmp_path):
    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(tmp_path), *identity, *args], check=True, capture_output=True)

    migrations = tmp_path / "duckbuild/migrations"
    migrations.mkdir(parents=True)
    for name in ("0001_a.sql", "0002_b.sql", "0002_c.sql"):
        (migrations / name).write_text(f"select '{name}';\n")
    git("init", "-b", "main")
    git("add", ".")
    git("commit", "-m", "One number twice")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert "0002_c.sql should be number 0003" in check_migrations(tmp_path)

    # Numbered right, but a database may have run it under the name it was pushed with.
    (migrations / "0002_c.sql").rename(migrations / "0003_c.sql")
    assert "0002_c.sql was pushed" in check_migrations(tmp_path)
    git("add", ".")
    git("commit", "-m", "Rename it")
    assert "0002_c.sql was pushed" in check_migrations(tmp_path)
    (migrations / "0002_c.sql").write_text("-- Renamed to 0003_d.sql\n")
    assert "renamed to 0003_d.sql, which isn't a migration" in check_migrations(tmp_path)
    (migrations / "0002_c.sql").write_text("-- Renamed to 0003_c.sql\n")
    assert check_migrations(tmp_path) == ""

    # One that's only committed here can still be renamed.
    (migrations / "0004_d.sql").write_text("select 4;\n")
    git("add", ".")
    git("commit", "-m", "Not pushed")
    (migrations / "0004_d.sql").rename(migrations / "0004_e.sql")
    assert check_migrations(tmp_path) == ""


def test_a_renamed_migration_that_ran_isnt_run_again(database_url):
    old, new = "0063_api_rate_limit.sql", "0111_api_rate_limit.sql"
    with psycopg.connect(database_url, autocommit=True) as conn:
        names = "select name from schema_migrations where name like '%api_rate_limit.sql'"
        assert conn.execute(names).fetchall() == [(new,)]  # A new database never has the old name.
        conn.execute("update schema_migrations set name = %s where name = %s", (old, new))
        conn.execute("update instance set api_rate_limit = 300")
        db.check_schema(conn)
        assert db.migrate(database_url) == []
        assert conn.execute(names).fetchall() == [(new,)]
        assert conn.execute("select api_rate_limit from instance").fetchone() == (300,)


def test_sealed_secret_opens_only_with_private_key():
    keys = sealing.generate_keypair()
    sealed = sealing.seal(keys.public, "md_token_abcdef123456")
    assert b"md_token" not in sealed
    assert sealing.open_sealed(keys.private, sealed) == "md_token_abcdef123456"
    assert sealing.hint("md_token_abcdef123456") == "3456"


def test_static_files_are_revalidated(app):
    response = app.client.get("/static/css/main.css")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-cache"


def test_asset_urls_carry_a_version(app):
    page = app.client.get("/login").text
    assert "/static/css/main.css?v=" in page and "/static/js/charts.js?v=" in page
    css = app.client.get("/static/css/main.css").text
    assert '@import url("layout.css?v=' in css


def test_processes_stop_when_the_database_is_newer_than_their_code(database_url):
    import psycopg
    import pytest

    from duckbuild import db

    with psycopg.connect(database_url, autocommit=True) as conn:
        db.check_schema(conn)  # Up to date: fine.
        conn.execute("insert into schema_migrations (name) values ('9999_from_the_future.sql')")
        with pytest.raises(db.SchemaChanged, match=r"9999_from_the_future\.sql"):
            db.check_schema(conn)
        conn.execute("delete from schema_migrations where name = '9999_from_the_future.sql'")


def test_log_colors_become_spans_and_text_stays_escaped():
    from duckbuild.web import ansi

    line = "\x1b[32m\x1b[1m Succeeded\x1b[0m model \x1b[36mmain.<orders>\x1b[0m & done"
    html = str(ansi.to_html(line))
    assert '<span class="ansi-green ansi-bold"> Succeeded</span>' in html
    assert '<span class="ansi-cyan">main.&lt;orders&gt;</span>' in html and "&amp; done" in html
    assert "\x1b" not in html and "<orders>" not in html
    assert ansi.strip(line) == " Succeeded model main.<orders> & done"
    # Extended colors and cursor codes are dropped, not shown.
    assert str(ansi.to_html("\x1b[38;5;208morange\x1b[0m\x1b[2K")) == "orange"
    assert '<span class="log-step">' in str(ansi.log_line("Step 1 of 2"))
    assert '<span class="log-command">' in str(ansi.log_line("$ dbt build --select x"))


def test_dbt_result_lines_are_marked_for_wrapping():
    from duckbuild.web import ansi

    assert '<span class="log-result">' in str(
        ansi.log_line("    \x1b[32mPassed\x1b[0m test  not_null_orders_id [3 of 9 in 0.2s]")
    )
    assert '<span class="log-result">' in str(ansi.log_line(" Succeeded model main.orders (table) [1 of 9]"))
    assert "log-result" not in str(ansi.log_line("Updated version available for dbt_utils@1.3.3: 1.4.1"))
