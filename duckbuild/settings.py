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
    # Public URL people reach the instance at, e.g. https://duckbuild.example.com.
    # Passkeys are bound to its host name.
    base_url: str
    # Base64 X25519 public key that secrets are sealed to. The web app needs only this.
    secrets_public_key: str | None
    # Base64 X25519 private key. Only the worker gets it.
    secrets_private_key: str | None
    # The key the worker seals read-only query tokens to. The semantic service alone holds its private half.
    semantic_public_key: str | None = None
    # Encrypts the key the web app proves itself to a single sign-on provider with. Only the web app gets it.
    sign_in_key: str | None = None
    # The semantic service, on the internal network.
    semantic_url: str = "http://semantic:8001"
    # Where run artifacts are kept. Object storage can replace this later.
    artifacts_dir: Path = Path("/var/lib/duckbuild/artifacts")
    # Scratch space for the git mirror and run checkouts.
    work_dir: Path = Path("/var/lib/duckbuild/work")
    # dbt binaries the worker installs, one per version: <dbt_dir>/<version>/dbt.
    dbt_dir: Path = Path("/var/lib/duckbuild/dbt")
    # Where dbt Labs publishes them, and the version each release channel points to.
    dbt_cdn_url: str = "https://public.cdn.getdbt.com/fs"
    duckdb_version_url: str = "https://api.motherduck.com/latest_supported_duckdb_version.txt"
    github_api_url: str = "https://api.github.com"
    # Baked into published images: a release's version or the branch ("main"), and the commit.
    version: str | None = None
    revision: str | None = None
    # Set by bin/dev: offers what only someone working on Duckbuild needs.
    dev: bool = False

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
        database_url=os.environ.get("DATABASE_URL", "postgresql://duckbuild@localhost/duckbuild"),
        base_url=os.environ.get("DUCKBUILD_BASE_URL", "http://localhost:8000").rstrip("/"),
        secrets_public_key=os.environ.get("DUCKBUILD_SECRETS_PUBLIC_KEY") or None,
        secrets_private_key=os.environ.get("DUCKBUILD_SECRETS_PRIVATE_KEY") or None,
        semantic_public_key=os.environ.get("DUCKBUILD_SEMANTIC_PUBLIC_KEY") or None,
        sign_in_key=os.environ.get("DUCKBUILD_SIGN_IN_KEY") or None,
        semantic_url=os.environ.get("DUCKBUILD_SEMANTIC_URL", "http://semantic:8001").rstrip("/"),
        artifacts_dir=Path(os.environ.get("DUCKBUILD_ARTIFACTS_DIR", "/var/lib/duckbuild/artifacts")),
        work_dir=Path(os.environ.get("DUCKBUILD_WORK_DIR", "/var/lib/duckbuild/work")),
        dbt_dir=Path(os.environ.get("DUCKBUILD_DBT_DIR", "/var/lib/duckbuild/dbt")),
        # Only for GitHub Enterprise Server.
        github_api_url=os.environ.get("DUCKBUILD_GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        version=os.environ.get("DUCKBUILD_VERSION") or None,
        revision=os.environ.get("DUCKBUILD_REVISION") or None,
        dev=os.environ.get("DUCKBUILD_DEV") == "1",
    )
