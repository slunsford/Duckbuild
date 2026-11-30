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
    # Public URL people reach the instance at, e.g. https://duck-wrangler.example.com.
    # Passkeys are bound to its host name.
    base_url: str
    # Base64 X25519 public key that secrets are sealed to. The web app needs only this.
    secrets_public_key: str | None
    # Base64 X25519 private key. Only the worker gets it.
    secrets_private_key: str | None
    # The key the worker seals read-only query tokens to. The semantic service alone holds its private half.
    semantic_public_key: str | None = None
    # The semantic service, on the internal network.
    semantic_url: str = "http://semantic:8001"
    # Where run artifacts are kept. Object storage can replace this later.
    artifacts_dir: Path = Path("/var/lib/duck-wrangler/artifacts")
    # Scratch space for the git mirror and run checkouts.
    work_dir: Path = Path("/var/lib/duck-wrangler/work")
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
        database_url=os.environ.get("DATABASE_URL", "postgresql://duck_wrangler@localhost/duck_wrangler"),
        base_url=os.environ.get("DUCK_WRANGLER_BASE_URL", "http://localhost:8000").rstrip("/"),
        secrets_public_key=os.environ.get("DUCK_WRANGLER_SECRETS_PUBLIC_KEY") or None,
        secrets_private_key=os.environ.get("DUCK_WRANGLER_SECRETS_PRIVATE_KEY") or None,
        semantic_public_key=os.environ.get("DUCK_WRANGLER_SEMANTIC_PUBLIC_KEY") or None,
        semantic_url=os.environ.get("DUCK_WRANGLER_SEMANTIC_URL", "http://semantic:8001").rstrip("/"),
        artifacts_dir=Path(os.environ.get("DUCK_WRANGLER_ARTIFACTS_DIR", "/var/lib/duck-wrangler/artifacts")),
        work_dir=Path(os.environ.get("DUCK_WRANGLER_WORK_DIR", "/var/lib/duck-wrangler/work")),
        dbt_dir=Path(os.environ.get("DUCK_WRANGLER_DBT_DIR", "/opt/dbt")),
        # Only for GitHub Enterprise Server.
        github_api_url=os.environ.get("DUCK_WRANGLER_GITHUB_API_URL", "https://api.github.com").rstrip("/"),
    )
