"""Which dbt runs: the instance's, kept current from a dbt release channel, or a version an environment pins.

The worker installs them (worker/dbt_install.py). This is the database side the web app and the worker share.
"""

import re
from typing import Any

from duckbuild.db import Conn

CHANNELS = {
    "stable": "Stable",
    "latest": "Latest",
    "extended": "Extended",
}
CHANNEL_HINTS = {
    "stable": "Releases dbt Labs recommends.",
    "latest": "Every release, as soon as it's out.",
    "extended": "Releases supported for longer, which move less often.",
}
MODES = {
    "off": "Off",
    "notify": "Tell Admins",
    "auto": "Install Automatically",
}
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")


def version_key(version: str) -> tuple[tuple[int, ...], bool]:
    """Sort key: numeric parts, then a release after its prereleases (2.0.0 > 2.0.0-rc1)."""
    match = re.match(r"v?(\d+(?:\.\d+)*)(.*)", version)
    if not match:
        return ((), False)
    return (tuple(int(p) for p in match[1].split(".")), match[2] == "")


def pinned(conn: Conn) -> dict[str, list[str]]:
    """Each pinned version, with the environments that pin it."""
    out: dict[str, list[str]] = {}
    for row in conn.execute(
        "select dbt_version, name from environments where dbt_version is not null and kind = 'deployed'"
        " order by lower(name)"
    ).fetchall():
        out.setdefault(row["dbt_version"], []).append(row["name"])
    return out


def installs(conn: Conn) -> list[dict[str, Any]]:
    rows = conn.execute("select * from dbt_installs").fetchall()
    return sorted(rows, key=lambda r: version_key(r["version"]), reverse=True)


def want(conn: Conn, version: str) -> None:
    """Ask the worker to install a version, if it hasn't. A failed one is tried again."""
    conn.execute(
        "insert into dbt_installs (version) values (%s)"
        " on conflict (version) do update set status = 'wanted', error = null, requested_at = now()"
        " where dbt_installs.status = 'failed'",
        (version,),
    )


def save_settings(conn: Conn, channel: str, mode: str) -> dict[str, str]:
    errors = {}
    if channel not in CHANNELS:
        errors["dbt_channel"] = "Choose a release channel."
    if mode not in MODES:
        errors["dbt_mode"] = "Choose how new dbt versions are installed."
    if errors:
        return errors
    row = conn.execute("select dbt_channel from instance").fetchone()
    assert row is not None
    conn.execute("update instance set dbt_channel = %s, dbt_mode = %s", (channel, mode))
    if row["dbt_channel"] != channel:
        conn.execute(
            "update instance set dbt_available = null, dbt_blocked = null, dbt_check_error = null,"
            " dbt_check_requested_at = now()"
        )
    return {}


def available(instance: dict[str, Any]) -> bool:
    return bool(instance["dbt_available"]) and instance["dbt_available"] != instance["dbt_version"]
