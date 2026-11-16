"""Process settings, read from environment variables.

Only what a process needs to start lives here. Everything else (branding,
environments, schedules) is instance config, kept in Postgres and set in the UI.
"""

import os
from dataclasses import dataclass
from functools import cache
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
    )
