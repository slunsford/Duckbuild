import psycopg

from duck_wrangler import db, sealing


def test_migrations_apply_once(database_url):
    assert db.migrate(database_url) == []
    with psycopg.connect(database_url) as conn:
        row = conn.execute("select name, sign_in_method from instance").fetchone()
    assert row is not None
    name, method = row
    assert (name, method) == ("Duck Wrangler", "passkeys")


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

    from duck_wrangler import db

    with psycopg.connect(database_url, autocommit=True) as conn:
        db.check_schema(conn)  # Up to date: fine.
        conn.execute("insert into schema_migrations (name) values ('9999_from_the_future.sql')")
        with pytest.raises(db.SchemaChanged, match=r"9999_from_the_future\.sql"):
            db.check_schema(conn)
        conn.execute("delete from schema_migrations where name = '9999_from_the_future.sql'")


def test_log_colors_become_spans_and_text_stays_escaped():
    from duck_wrangler.web import ansi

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
    from duck_wrangler.web import ansi

    assert '<span class="log-result">' in str(
        ansi.log_line("    \x1b[32mPassed\x1b[0m test  not_null_orders_id [3 of 9 in 0.2s]")
    )
    assert '<span class="log-result">' in str(ansi.log_line(" Succeeded model main.orders (table) [1 of 9]"))
    assert "log-result" not in str(ansi.log_line("Updated version available for dbt_utils@1.3.3: 1.4.1"))
