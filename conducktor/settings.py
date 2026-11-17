"""Process settings, read from environment variables.

Only what a process needs to start lives here. Everything else (branding,
environments, schedules) is instance config, kept in Postgres and set in the UI.
"""

import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_url: str
    # Public URL people reach the instance at, e.g. https://conducktor.example.com.
    # Passkeys are bound to its host name.
    base_url: str
    # Base64 X25519 public key that secrets are sealed to. The web app needs only this.
    secrets_public_key: str | None
    # Base64 X25519 private key. Only the worker gets it.
    secrets_private_key: str | None
    # Where run artifacts are kept. Object storage can replace this later.
    artifacts_dir: Path = Path("/var/lib/conducktor/artifacts")
    # Scratch space for the git mirror and run checkouts.
    work_dir: Path = Path("/var/lib/conducktor/work")
    # Pinned dbt binaries, one per version: <dbt_dir>/<version>/dbt.
    dbt_dir: Path = Path("/opt/dbt")
    duckdb_version_url: str = "https://api.motherduck.com/latest_supported_duckdb_version.txt"
    github_api_url: str = "https://api.github.com"

    @property
    def rp_id(self) -> str:
        return urlsplit(self.base_url).hostname or "localhost"

    @property
    def origin(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def secure_cookies(self) -> bool:
        return urlsplit(self.base_url).scheme == "https"


@cache
def get_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "postgresql://conducktor@localhost/conducktor"),
        base_url=os.environ.get("CONDUCKTOR_BASE_URL", "http://localhost:8000").rstrip("/"),
        secrets_public_key=os.environ.get("CONDUCKTOR_SECRETS_PUBLIC_KEY") or None,
        secrets_private_key=os.environ.get("CONDUCKTOR_SECRETS_PRIVATE_KEY") or None,
        artifacts_dir=Path(os.environ.get("CONDUCKTOR_ARTIFACTS_DIR", "/var/lib/conducktor/artifacts")),
        work_dir=Path(os.environ.get("CONDUCKTOR_WORK_DIR", "/var/lib/conducktor/work")),
        dbt_dir=Path(os.environ.get("CONDUCKTOR_DBT_DIR", "/opt/dbt")),
        # Only for GitHub Enterprise Server.
        github_api_url=os.environ.get("CONDUCKTOR_GITHUB_API_URL", "https://api.github.com").rstrip("/"),
    )
