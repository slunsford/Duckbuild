"""Installing dbt: the instance's, kept current from a dbt release channel, and every version an environment pins.

dbt Labs publishes a binary per platform at <cdn>/cli/fs-v<version>-<target>.tar.gz, and the version each release
channel points to in <cdn>/versions.json. The worker checks the instance's channel every hour, in a thread of its
own so a download never holds up runs, and installs into its dbt volume as <version>/dbt. The first version it
finds is installed straight away, whatever the settings say, so a new instance can run dbt without anyone
installing it. After that, a new version installs as Settings → Updates says, within the update window, and only
when MotherDuck supports the DuckDB it bundles. Versions nothing uses any more are removed.

A run that needs a version that isn't there yet installs it first, rather than failing.
"""

import logging
import platform
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from duckbuild import dbt_versions, mail, updates
from duckbuild.db import Conn
from duckbuild.worker import versions
from duckbuild.worker.errors import RunError

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(hours=1)
TICK_SECONDS = 30
# One install at a time in this process: the maintenance thread and a run can want the same version.
_lock = threading.Lock()


def target() -> str:
    """dbt's name for this machine's platform."""
    system, machine = platform.system().lower(), platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if system == "linux" and (arm or machine == "x86_64"):
        return f"{'aarch64' if arm else 'x86_64'}-unknown-linux-gnu"
    if system == "darwin" and (arm or machine == "x86_64"):
        return f"{'aarch64' if arm else 'x86_64'}-apple-darwin"
    raise RunError(f"dbt has no build for {system} on {machine}.")


def channel_version(cdn: str, channel: str) -> str:
    import json

    try:
        with urllib.request.urlopen(f"{cdn}/versions.json", timeout=30) as response:
            published = json.load(response)
        return str(published[channel]["tag"]).removeprefix("v")
    except (OSError, ValueError, LookupError, TypeError) as e:
        raise RunError(f"Couldn't read dbt's {channel} channel: {e}") from e


def install(dbt_dir: Path, cdn: str, version: str) -> Path:
    """Download and unpack a dbt version as <dbt_dir>/<version>/dbt, unless it's there. Returns the binary."""
    binary = dbt_dir / version / "dbt"
    with _lock:
        if binary.is_file():
            return binary
        dbt_dir.mkdir(parents=True, exist_ok=True)
        url = f"{cdn}/cli/fs-v{version}-{target()}.tar.gz"
        staging = Path(tempfile.mkdtemp(prefix=f".{version}-", dir=dbt_dir))
        try:
            archive = staging / "dbt.tar.gz"
            with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as out:
                shutil.copyfileobj(response, out)
            unpacked = staging / version
            with tarfile.open(archive) as tar:
                tar.extractall(unpacked, filter="data")
            archive.unlink()
            if not (unpacked / "dbt").is_file():
                raise RunError(f"The dbt {version} download has no dbt binary in it.")
            (unpacked / "dbt").chmod(0o755)
            unpacked.rename(dbt_dir / version)
        except (OSError, tarfile.TarError) as e:
            raise RunError(f"Couldn't install dbt {version} from {url}: {e}") from e
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        log.info("Installed dbt %s", version)
        return binary


def ensure(conn: Conn, dbt_dir: Path, cdn: str, version: str) -> tuple[Path, str]:
    """Install a version if it isn't, and record it. Returns the binary and the DuckDB it bundles."""
    try:
        binary = install(dbt_dir, cdn, version)
        duckdb = versions.bundled_duckdb(binary)
    except RunError as e:
        conn.execute(
            "insert into dbt_installs (version, status, error) values (%s, 'failed', %s)"
            " on conflict (version) do update set status = 'failed', error = excluded.error",
            (version, str(e)),
        )
        raise
    conn.execute(
        "insert into dbt_installs (version, status, duckdb_version, installed_at) values (%s, 'installed', %s, now())"
        " on conflict (version) do update set status = 'installed', duckdb_version = excluded.duckdb_version,"
        " error = null, installed_at = coalesce(dbt_installs.installed_at, now())",
        (version, duckdb),
    )
    return binary, duckdb


def default_version(conn: Conn, cdn: str) -> tuple[str, bool]:
    """The instance's dbt, or the version its channel offers if none is installed yet, and whether it's that."""
    instance = conn.execute("select dbt_version, dbt_channel from instance").fetchone()
    assert instance is not None
    if instance["dbt_version"]:
        return instance["dbt_version"], False
    return channel_version(cdn, instance["dbt_channel"]), True


class Maintainer:
    """Keeps the worker's dbt installs in step with the instance's settings and its environments' pins."""

    def __init__(self, worker: Any):
        self.worker = worker
        self.dbt_dir: Path = worker.settings.dbt_dir
        self.cdn: str = worker.settings.dbt_cdn_url

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        with self.worker.connect() as conn:
            instance = conn.execute("select * from instance").fetchone()
            assert instance is not None
            if (
                instance["dbt_check_requested_at"] is not None
                or (
                    instance["dbt_mode"] != "off"
                    and (
                        instance["dbt_checked_at"] is None or now - instance["dbt_checked_at"] >= CHECK_EVERY
                    )
                )
                or instance["dbt_version"] is None
            ):
                self.check(conn, instance, now)
                instance = conn.execute("select * from instance").fetchone()
                assert instance is not None
            if instance["dbt_version"] is None and instance["dbt_available"]:
                self.switch(conn, instance["dbt_available"], first=True)
            elif dbt_versions.available(instance) and not instance["dbt_blocked"]:
                requested = instance["dbt_install_requested_at"] is not None
                if requested or (instance["dbt_mode"] == "auto" and updates.window(instance).contains(now)):
                    self.switch(conn, instance["dbt_available"])
                elif (
                    instance["dbt_mode"] == "notify" and instance["dbt_notified"] != instance["dbt_available"]
                ):
                    alert_available(conn, self.worker.settings.base_url, instance)
                    conn.execute("update instance set dbt_notified = %s", (instance["dbt_available"],))
            conn.execute("update instance set dbt_install_requested_at = null")
            self.install_wanted(conn)
            self.remove_unused(conn)

    def check(self, conn: Conn, instance: dict[str, Any], now: datetime) -> None:
        try:
            version = channel_version(self.cdn, instance["dbt_channel"])
        except RunError as e:
            conn.execute(
                "update instance set dbt_checked_at = %s, dbt_check_requested_at = null, dbt_check_error = %s",
                (now, str(e)),
            )
            return
        conn.execute(
            "update instance set dbt_checked_at = %s, dbt_check_requested_at = null, dbt_check_error = null,"
            " dbt_available = %s, dbt_blocked = case when dbt_available = %s then dbt_blocked end",
            (now, version, version),
        )

    def switch(self, conn: Conn, version: str, first: bool = False) -> None:
        """Make a version the instance's dbt, once it's installed and MotherDuck can take its DuckDB."""
        try:
            _, duckdb = ensure(conn, self.dbt_dir, self.cdn, version)
        except RunError as e:
            conn.execute("update instance set dbt_check_error = %s", (str(e),))
            return
        if not first:
            try:
                supported = versions.supported_duckdb_version(self.worker.settings.duckdb_version_url)
            except RunError as e:
                conn.execute("update instance set dbt_check_error = %s", (str(e),))
                return
            if versions.version_key(duckdb) > versions.version_key(supported):
                conn.execute(
                    "update instance set dbt_blocked = %s",
                    (
                        f"dbt {version} bundles DuckDB {duckdb}, newer than MotherDuck supports ({supported}). It"
                        " installs once MotherDuck catches up.",
                    ),
                )
                return
        conn.execute("update instance set dbt_version = %s, dbt_blocked = null", (version,))
        log.info("dbt %s is now the instance's dbt", version)

    def install_wanted(self, conn: Conn) -> None:
        """Versions environments pin, and any asked for, installed ahead of the runs that need them."""
        for version in sorted(set(dbt_versions.pinned(conn)) | wanted(conn)):
            row = conn.execute("select status from dbt_installs where version = %s", (version,)).fetchone()
            if row and row["status"] in ("installed", "failed"):
                continue
            try:
                ensure(conn, self.dbt_dir, self.cdn, version)
            except RunError as e:
                log.warning("%s", e)

    def remove_unused(self, conn: Conn) -> None:
        """Remove versions neither the instance nor any environment uses."""
        instance = conn.execute("select dbt_version, dbt_available from instance").fetchone()
        assert instance is not None
        keep = set(dbt_versions.pinned(conn)) | wanted(conn) | {instance["dbt_version"]}
        if not self.dbt_dir.is_dir() or instance["dbt_version"] is None:
            return
        with _lock:
            for path in self.dbt_dir.iterdir():
                if path.name.startswith(".") or path.name in keep or not (path / "dbt").exists():
                    continue
                shutil.rmtree(path, ignore_errors=True)
                log.info("Removed dbt %s, which nothing uses", path.name)
        conn.execute(
            "delete from dbt_installs where not (version = any(%s))", (sorted(v for v in keep if v),)
        )


def wanted(conn: Conn) -> set[str]:
    return {
        r["version"]
        for r in conn.execute("select version from dbt_installs where status = 'wanted'").fetchall()
    }


def alert_available(conn: Conn, base_url: str, instance: dict[str, Any]) -> int | None:
    from duckbuild import alerts

    to = updates.admin_emails(conn)
    if not to:
        return None
    version = instance["dbt_available"]
    message = updates._message(
        conn,
        base_url,
        kind="update",
        subject=f"dbt {version} is available",
        headline=f"dbt {version} is available",
        intro=f"Environments run dbt {instance['dbt_version']}. An admin can install the new version from"
        " Settings › Updates.",
        facts=[mail.Fact("Channel", dbt_versions.CHANNELS[instance["dbt_channel"]])],
    )
    return alerts.create_alert(conn, message, to=to)


def serve(worker: Any, stop: threading.Event | None = None) -> None:
    """The worker's dbt maintenance, in a thread of its own."""
    maintainer = Maintainer(worker)
    while stop is None or not stop.is_set():
        try:
            maintainer.tick()
        except Exception:
            log.exception("Keeping dbt installed failed; retrying shortly")
        time.sleep(TICK_SECONDS)
