import psycopg

from conducktor import db, sealing


def test_migrations_apply_once(database_url):
    assert db.migrate(database_url) == []
    with psycopg.connect(database_url) as conn:
        row = conn.execute("select name, sign_in_method from instance").fetchone()
    assert row is not None
    name, method = row
    assert (name, method) == ("Conducktor", "passkeys")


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
    assert '/static/css/main.css?v=' in page and '/static/js/charts.js?v=' in page
    css = app.client.get("/static/css/main.css").text
    assert '@import url("layout.css?v=' in css
