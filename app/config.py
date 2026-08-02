import secrets
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# The SECRET_KEY shipped as a placeholder in docker-compose.yml. It signs
# sessions and encrypts TOTP/integration secrets, so a production deployment
# that keeps this value has a publicly-known signing key.
PLACEHOLDER_SECRET_KEY = "change-me-to-a-long-random-string"


def _parse_host_entry(entry: str) -> str:
    """Reduce a single ALLOWED_HOSTS entry to a bare, lowercased hostname."""
    entry = entry.strip()
    if not entry:
        return ""
    if "://" in entry:  # drop scheme, e.g. https://host -> host
        entry = entry.split("://", 1)[1]
    entry = entry.split("/", 1)[0]  # drop any path
    if ":" in entry:  # drop port, e.g. host:8901 -> host
        entry = entry.rsplit(":", 1)[0]
    return entry.strip().lower()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    database_url: str = ""
    data_dir: Path = Path("./data")
    secret_key: str = ""
    base_url: str = "http://localhost:8080"
    max_upload_mb: int = 25
    session_ttl_hours: int = 72
    log_level: str = "info"
    admin_email: str = "admin@localhost"
    allowed_hosts: str = ""
    update_check: bool = True
    update_check_url: str = "https://api.github.com/repos/armtch-dev/asset-manager/releases/latest"
    update_check_token: str = ""
    asset_tag_prefix: str = "AT"
    org_name: str = ""

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    def parsed_allowed_hosts(self) -> list[str]:
        """Comma-separated ALLOWED_HOSTS parsed into bare hostnames.

        Each entry may carry a scheme, port, or path; only the hostname is
        kept ("https://assets.example.com/x" -> "assets.example.com",
        "127.0.0.1:8901" -> "127.0.0.1"). Wildcard patterns ("*.example.com")
        pass through unchanged. Empty/whitespace entries are dropped, so an
        empty setting yields [] (no host restriction).
        """
        hosts: list[str] = []
        for raw in self.allowed_hosts.split(","):
            host = _parse_host_entry(raw)
            if host:
                hosts.append(host)
        return hosts

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def resolved_database_url(self) -> str:
        return self.database_url or f"sqlite:///{self.data_dir / 'app.db'}"


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if not settings.secret_key:
        if settings.is_production:
            raise RuntimeError("SECRET_KEY must be set when ENVIRONMENT=production")
        settings.secret_key = secrets.token_urlsafe(32)
    elif settings.is_production and settings.secret_key == PLACEHOLDER_SECRET_KEY:
        raise RuntimeError(
            "SECRET_KEY is still set to the docker-compose.yml placeholder value. "
            "Generate a real one (e.g. `openssl rand -hex 32`) and set it before "
            "deploying to production."
        )
    return settings
