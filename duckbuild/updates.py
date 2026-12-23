"""Updates: what Settings → Updates shows and sets, and the alerts the updater sends.

The updater service (updater.py) follows a track (:stable or :main), set on that page, in the repository its own
image was published from, and reports what it finds into the instance row. This module is the database side both it and the web app use.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from duckbuild import mail, schedules
from duckbuild.db import Conn

MODES = {
    "off": "Off",
    "notify": "Send an Alert",
    "auto": "Install Automatically",
}
TRACKS = {
    "stable": "Releases",
    "main": "Every Push to main",
}
# An updater that hasn't reported in this long isn't running.
UPDATER_STALE_AFTER = timedelta(minutes=2)
ACTIVE = ("waiting", "installing", "rolling_back")


def describe(version: str | None, revision: str | None) -> str:
    """A release's version ("1.4.0"), or a branch build's name and short commit ("main · 3f2a9c1")."""
    short = (revision or "")[:7]
    if version and version != "main":
        return version
    if version and short:
        return f"{version} · {short}"
    return version or short or "unknown"


@dataclass(frozen=True)
class Window:
    start: time | None
    end: time | None
    timezone: str

    def contains(self, moment: datetime) -> bool:
        if self.start is None or self.end is None or self.start == self.end:
            return True
        local = moment.astimezone(schedules.zone(self.timezone)).time().replace(tzinfo=None)
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end  # Past midnight, e.g. 22:00 to 04:00.


def window(instance: dict[str, Any]) -> Window:
    return Window(instance["update_window_start"], instance["update_window_end"], instance["update_timezone"])


def format_time(value: time | None) -> str:
    return value.strftime("%H:%M") if value else ""


def split_image(ref: str) -> tuple[str, str]:
    """ghcr.io/acme/duckbuild:main → (ghcr.io/acme/duckbuild, main). A port's colon isn't a tag's."""
    ref = ref.split("@", 1)[0]
    name, _, tag = ref.rpartition(":")
    if not name or "/" in tag:
        return ref, "latest"
    return name, tag


def track(instance: dict[str, Any]) -> str:
    return instance["update_track"] or "stable"


def save_settings(conn: Conn, instance: dict[str, Any], form: dict[str, str]) -> dict[str, str]:
    """Save the page's settings. Returns errors by field, and saves nothing if there are any.

    The window applies only to automatic updates, of Duckbuild or of dbt, and the page sends it only then; otherwise
    it's kept as it was.
    """
    from duckbuild import dbt_versions

    errors: dict[str, str] = {}
    if form.get("track") not in TRACKS:
        errors["track"] = "Choose which builds to follow."
    mode = form.get("mode", "")
    if mode not in MODES:
        errors["mode"] = "Choose how updates are installed."
    dbt_channel, dbt_mode = form.get("dbt_channel", ""), form.get("dbt_mode", "")
    if dbt_channel not in dbt_versions.CHANNELS:
        errors["dbt_channel"] = "Choose a release channel."
    if dbt_mode not in dbt_versions.MODES:
        errors["dbt_mode"] = "Choose how new dbt versions are installed."
    if "notify" in (mode, dbt_mode) and not recipients(conn):
        errors["recipients"] = "Add a recipient first."  # The page says so under the choice itself.
    times: list[time | None] = [instance["update_window_start"], instance["update_window_end"]]
    timezone = instance["update_timezone"]
    if "auto" in (mode, dbt_mode):
        times = []
        for field in ("window_start", "window_end"):
            value = form.get(field, "").strip()
            try:
                times.append(time.fromisoformat(value) if value else None)
            except ValueError:
                errors[field] = "Enter a time like 02:00."
                times.append(None)
        if "window_start" not in errors and "window_end" not in errors:
            if (times[0] is None) != (times[1] is None):
                errors["window_end" if times[1] is None else "window_start"] = "Set both times, or neither."
            elif times[0] is not None and times[0] == times[1]:
                errors["window_end"] = "The window can't start and end at the same time."
        timezone = form.get("timezone", "UTC")
        try:
            schedules.zone(timezone)
        except schedules.ScheduleError:
            errors["timezone"] = "Choose a time zone."
    if errors:
        return errors
    conn.execute(
        "update instance set update_track = %s, update_mode = %s, update_window_start = %s,"
        " update_window_end = %s, update_timezone = %s",
        (form["track"], mode, times[0], times[1], timezone),
    )
    dbt_versions.save_settings(conn, dbt_channel, dbt_mode)
    if form["track"] != track(instance):
        # What was available came from the old track: check the new one now.
        conn.execute(
            "update instance set update_available_id = null, update_available_version = null,"
            " update_blocked = null, update_stable_is_main = false, update_check_error = null,"
            " update_check_requested_at = now()"
        )
    return {}


def request_check(conn: Conn) -> None:
    conn.execute("update instance set update_check_requested_at = now()")


def request_install(conn: Conn, user_id: int | None) -> None:
    conn.execute(
        "update instance set update_install_requested_at = now(), update_install_requested_by = %s",
        (user_id,),
    )


def cancel(conn: Conn) -> bool:
    """Cancel an update still waiting for runs to finish. Once installing, it can't be."""
    row = conn.execute(
        "update updates set status = 'cancelled', finished_at = now(), error = 'Cancelled before installing.'"
        " where status = 'waiting' returning id"
    ).fetchone()
    conn.execute("update instance set runs_paused_at = null, update_install_requested_at = null")
    return row is not None


def updater_running(instance: dict[str, Any], now: datetime | None = None) -> bool:
    seen = instance["updater_seen_at"]
    return seen is not None and (now or datetime.now(UTC)) - seen < UPDATER_STALE_AFTER


def available(instance: dict[str, Any]) -> bool:
    return (
        bool(instance["update_available_id"])
        and instance["update_available_id"] != instance["update_running_id"]
    )


def active(conn: Conn) -> dict[str, Any] | None:
    return conn.execute(
        "select * from updates where status in ('waiting', 'installing', 'rolling_back')"
    ).fetchone()


def history(conn: Conn, limit: int = 20) -> list[dict[str, Any]]:
    return conn.execute(
        "select u.*, p.display_name as requested_by_name from updates u"
        " left join users p on p.id = u.requested_by order by u.id desc limit %s",
        (limit,),
    ).fetchall()


def running_runs(conn: Conn) -> int:
    """Runs and maintenance tasks going now, which an update waits for."""
    row = conn.execute(
        "select (select count(*) from runs where status = 'running')"
        " + (select count(*) from tasks where status = 'running') as n"
    ).fetchone()
    assert row is not None
    return row["n"]


# Alerts, to the recipients chosen on the page


def alert_admins(conn: Conn) -> list[dict[str, Any]]:
    """Every active admin, and whether they were picked to get update alerts."""
    return conn.execute(
        "select id, display_name, lower(email) as email, update_alerts from users"
        " where kind = 'person' and role = 'admin' and disabled_at is null order by lower(display_name), id"
    ).fetchall()


def recipients(conn: Conn) -> list[str]:
    return [a["email"] for a in alert_admins(conn) if a["update_alerts"]]


def set_recipient(conn: Conn, user_id: int, on: bool) -> str | None:
    """Pick an admin to get update alerts, or stop them. Returns their email address, or None if they aren't one."""
    row = conn.execute(
        "update users set update_alerts = %s where id = %s and kind = 'person' and role = 'admin'"
        " and disabled_at is null returning email",
        (on, user_id),
    ).fetchone()
    return row["email"] if row else None


def _message(
    conn: Conn, base_url: str, *, kind: str, subject: str, headline: str, intro: str, facts, error=None
):
    instance = conn.execute("select name, accent_color from instance").fetchone()
    assert instance is not None
    link = f"{base_url}/admin/updates"
    return mail.Message(
        kind=kind,
        instance_name=instance["name"],
        accent=instance["accent_color"],
        subject=f"[{instance['name']}] {subject}",
        headline=headline,
        intro=intro,
        facts=facts,
        link=link,
        link_label="Open Update Settings",
        error=error,
    )


def alert_available(conn: Conn, base_url: str, instance: dict[str, Any]) -> int | None:
    from duckbuild import alerts

    to = recipients(conn)
    if not to:
        return None
    version = instance["update_available_version"]
    message = _message(
        conn,
        base_url,
        kind="update",
        subject=f"Update available: {version}",
        headline=f"{version} is available",
        intro=f"This instance runs {instance['update_running_version']}. An admin can install the update from"
        " Settings › Updates.",
        facts=[mail.Fact("Image", instance["update_image"], code=True)],
    )
    return alerts.create_alert(conn, message, to=to)


def alert_failed(conn: Conn, base_url: str, update: dict[str, Any]) -> int | None:
    from duckbuild import alerts

    to = recipients(conn)
    if not to:
        return None
    rolled_back = update["status"] == "rolled_back"
    facts = [mail.Fact("Image", update["image"], code=True)]
    if update["backup"]:
        facts.append(mail.Fact("Backup", update["backup"], code=True))
    message = _message(
        conn,
        base_url,
        kind="failure",
        subject=f"Update to {update['to_version']} {'rolled back' if rolled_back else 'failed'}",
        headline=f"Updating to {update['to_version']} failed",
        intro=(
            f"The instance is back on {update['from_version']}."
            if rolled_back
            else "It couldn't be rolled back on its own. Settings › Updates has the details."
        ),
        facts=facts,
        error=update["error"],
    )
    return alerts.create_alert(conn, message, to=to)
