import ipaddress
import re
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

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

    # Serve the built-in MCP connector at /mcp (see app/mcp_server.py). Off by
    # default: enabling it publishes an AI-agent entry point to the inventory,
    # so it is an explicit operator decision. Requests require an API token
    # or an OAuth grant, with access limited by the associated role.
    mcp_enabled: bool = False

    # Optional S3-compatible object storage for attachments (uploads, photos,
    # PDFs). Unset -> attachments stay on the local filesystem under files_dir.
    # S3_ENDPOINT_URL is optional for AWS S3 but required in practice for
    # S3-compatible providers such as Backblaze B2
    # (e.g. https://s3.us-west-004.backblazeb2.com). A scheme-less value is
    # normalized to https:// by validate_storage_settings(); anything else
    # malformed fails startup.
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = ""
    s3_prefix: str = ""

    # Optional OpenAI-compatible LLM provider (OpenRouter, OpenAI, Ollama,
    # vLLM, ...). Off by default; when enabled, AI_BASE_URL and AI_MODEL are
    # required. AI_API_KEY may stay empty for providers without auth (e.g. a
    # local Ollama). Anything submitted to the provider (pasted text, lookup
    # names) leaves the network — documented in the README.
    ai_enabled: bool = False
    ai_base_url: str = ""  # e.g. https://openrouter.ai/api/v1 — scheme-less gets https://
    ai_api_key: str = ""
    ai_model: str = ""  # e.g. openrouter/anthropic/claude-sonnet-4, gpt-4o-mini
    ai_timeout_seconds: float = 60.0
    ai_max_input_chars: int = 20000
    ai_max_tokens: int = 1024

    # Optional Dell TechDirect API credentials for the warranty lookup. Both
    # must be set together or the Dell warranty connector stays inert.
    dell_api_client_id: str = ""
    dell_api_client_secret: str = ""

    @property
    def mcp_origin(self) -> str:
        """Canonical origin for MCP discovery, excluding userinfo, path and query."""
        try:
            parts = urlsplit(self.base_url.strip())
            host, port = parts.hostname, parts.port
            if parts.scheme.lower() not in ("http", "https") or not host:
                return ""
            host = host.lower()
            if ":" in host:
                host = f"[{host}]"
            scheme = parts.scheme.lower()
            suffix = f":{port}" if port is not None and port != {"http": 80, "https": 443}[scheme] else ""
            return f"{scheme}://{host}{suffix}"
        except ValueError:
            return ""

    def mcp_configuration_warnings(self) -> list[str]:
        """Describe public connector configuration issues without blocking local use."""
        value = self.base_url.strip()
        try:
            parts = urlsplit(value)
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            return ["BASE_URL has an invalid host or port."]
        warnings = []
        if parts.scheme != "https":
            warnings.append("Use HTTPS in BASE_URL for public access.")
        if parts.username is not None or parts.password is not None or not host:
            warnings.append("BASE_URL must have a valid hostname without credentials.")
        else:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                labels = host.split(".")
                if len(host) > 253 or any(
                    not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                    for label in labels
                ):
                    warnings.append("BASE_URL has an invalid hostname.")
                if host == "localhost" or host.endswith(".localhost"):
                    warnings.append("Localhost is not reachable by a remote client.")
            else:
                if not address.is_global:
                    warnings.append("The BASE_URL IP address is not public.")
        if parts.path not in ("", "/") or parts.query or parts.fragment or "?" in value or "#" in value:
            warnings.append("BASE_URL must be an origin without a path, query, or fragment.")
        if port is not None and port != 443:
            warnings.append("Use public HTTPS port 443 for the connector.")
        hosts = self.parsed_allowed_hosts()
        if host and hosts and not any(
            pattern == "*" or pattern == host or
            (pattern.startswith("*.") and host.endswith(pattern[1:]))
            for pattern in hosts
        ):
            warnings.append("ALLOWED_HOSTS does not include the BASE_URL hostname.")
        return warnings

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def storage_backend(self) -> str:
        """"s3" when the S3 credentials trio is fully set, else "local"."""
        if self.s3_bucket and self.s3_access_key_id and self.s3_secret_access_key:
            return "s3"
        return "local"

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


# Set together or not at all: a partial trio is a misconfiguration, not a
# silent fallback to local disk (that would quietly write uploads to a
# container filesystem the operator believes is object storage).
_S3_REQUIRED = (
    ("S3_BUCKET", "s3_bucket"),
    ("S3_ACCESS_KEY_ID", "s3_access_key_id"),
    ("S3_SECRET_ACCESS_KEY", "s3_secret_access_key"),
)


# Hostnames (and IPv4 literals) only: letters, digits, dots and hyphens. An
# endpoint whose host falls outside this is a typo, not an exotic provider.
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$")

_ENDPOINT_FIX = (
    "Set S3_ENDPOINT_URL to the provider's S3 API endpoint including the scheme, "
    "e.g. https://s3.us-west-004.backblazeb2.com (http:// is accepted for a "
    "local MinIO), or leave it unset to use AWS S3."
)


def normalize_s3_endpoint(raw: str) -> str:
    """Return the endpoint with a scheme, or raise RuntimeError if unusable.

    A scheme-less value ("s3.us-west-002.backblazeb2.com") gets https://
    prepended: no S3/B2 provider serves its API without TLS, and the
    alternative — boto3 accepting the string and failing on the first upload —
    is exactly the production incident this guards against. http:// is left
    alone (MinIO on a LAN) and https:// is never downgraded.
    """
    value = raw.strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"https://{value}"
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https"):
        raise RuntimeError(
            f"Invalid S3_ENDPOINT_URL {raw!r}: unsupported scheme "
            f"{parts.scheme or '(none)'!r}. " + _ENDPOINT_FIX
        )
    host = parts.hostname or ""
    if not _HOST_RE.match(host):
        raise RuntimeError(
            f"Invalid S3_ENDPOINT_URL {raw!r}: not a parseable host. " + _ENDPOINT_FIX
        )
    return value


def validate_storage_settings(settings: Settings) -> None:
    """Fail fast when S3 storage is half-configured; normalize the endpoint URL."""
    missing = [name for name, attr in _S3_REQUIRED if not getattr(settings, attr)]
    if missing and len(missing) != len(_S3_REQUIRED):
        provided = [name for name, attr in _S3_REQUIRED if getattr(settings, attr)]
        raise RuntimeError(
            "Incomplete S3 storage configuration: "
            f"{', '.join(provided)} set but {', '.join(missing)} missing. "
            "Set all of S3_BUCKET, S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY to use "
            "S3-compatible storage, or none of them to keep attachments on local disk."
        )
    # Rewritten in place so every later reader (build_client, the startup log)
    # sees the scheme-carrying value.
    settings.s3_endpoint_url = normalize_s3_endpoint(settings.s3_endpoint_url)


def validate_ai_settings(settings: Settings) -> None:
    """Fail fast on a half-configured AI provider; normalize the base URL."""
    if not settings.ai_enabled:
        return
    if not settings.ai_base_url.strip():
        raise RuntimeError(
            "AI is enabled (AI_ENABLED=true) but AI_BASE_URL is not set. "
            "Set the OpenAI-compatible API base URL, e.g. "
            "https://openrouter.ai/api/v1, or disable AI with AI_ENABLED=false."
        )
    if not settings.ai_model.strip():
        raise RuntimeError(
            "AI is enabled (AI_ENABLED=true) but AI_MODEL is not set. "
            "Set the model name, e.g. openrouter/anthropic/claude-sonnet-4, "
            "or disable AI with AI_ENABLED=false."
        )
    settings.ai_base_url = normalize_ai_base_url(settings.ai_base_url)


def normalize_ai_base_url(raw: str) -> str:
    """Return the base URL with a scheme; raise RuntimeError if unusable.

    A scheme-less value gets https:// (the same normalization as the S3
    endpoint); http:// is left alone for local providers (Ollama, vLLM).
    """
    value = raw.strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"https://{value}"
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https"):
        raise RuntimeError(
            f"Invalid AI_BASE_URL {raw!r}: unsupported scheme "
            f"{parts.scheme or '(none)'!r}. Use http:// or https://."
        )
    host = parts.hostname or ""
    if not _HOST_RE.match(host):
        raise RuntimeError(f"Invalid AI_BASE_URL {raw!r}: not a parseable host.")
    return value.rstrip("/")


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    validate_storage_settings(settings)
    validate_ai_settings(settings)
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
