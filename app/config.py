import secrets
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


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
    admin_email: str = ""
    admin_password: str = ""
    update_check: bool = True
    update_check_url: str = "https://api.github.com/repos/armtch-dev/asset-manager/releases/latest"
    update_check_token: str = ""

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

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
    return settings
