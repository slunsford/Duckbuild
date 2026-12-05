from importlib import resources

from psycopg.rows import dict_row

from duckbuild.db import Conn


def test_a_copied_built_in_icon_becomes_its_name(postgresql):
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0079":
                conn.execute(f.read_bytes())
        conn.execute(
            "insert into brand_images (kind, content_type, data, width, height) values ('icon', 'image/png', 'x', 1, 1)"
        )

        def migrate(version: str | None) -> dict:
            conn.execute("begin")
            conn.execute("update instance set icon_version = %s", (version,))
            conn.execute(next(f for f in files if f.name.startswith("0079")).read_bytes())
            row = conn.execute(
                "select built_in_icon, icon_version, exists (select from brand_images) as stored from instance"
            ).fetchone()
            conn.execute("rollback")
            assert row is not None
            return row

        assert migrate("a1fbcbbaa5") == {"built_in_icon": "mallard", "icon_version": None, "stored": False}
        assert migrate("fff7b3f1d2") == {"built_in_icon": None, "icon_version": None, "stored": False}
        assert migrate("0123456789") == {"built_in_icon": None, "icon_version": "0123456789", "stored": True}
