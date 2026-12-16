"""Connector framework: normalized types, connector registry, settings encryption.

Connectors turn provider APIs (JumpCloud, Intune, ...) into the normalized
``ExternalDevice`` / ``ExternalUser`` types so the sync engine in
``app.services.sync`` stays provider-agnostic.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import random
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Protocol

import httpx
from cryptography.fernet import Fernet

from app.config import get_settings


@dataclass
class ExternalDevice:
    """Provider-agnostic device record produced by connectors."""

    external_id: str
    serial_number: str | None = None
    name: str = ""
    hostname: str | None = None
    os: str | None = None
    os_version: str | None = None
    cpu: str | None = None
    memory_gb: float | None = None
    storage_gb: float | None = None
    mac_addresses: list[str] = field(default_factory=list)
    agent_version: str | None = None
    last_contact_at: datetime | None = None
    model: str | None = None
    brand: str | None = None
    category_hint: str | None = None  # e.g. "Laptop" / "Desktop" / "Mobile Phone" / "Tablet"
    #: Provider user id (``ExternalUser.external_id``) the device is bound to
    #: upstream, when the provider exposes exactly one such binding. The sync
    #: engine turns it into an assignment (create-only; see services.sync).
    assigned_user_external_id: str | None = None
    raw: dict = field(default_factory=dict)


@dataclass
class ExternalUser:
    """Provider-agnostic user record produced by connectors."""

    external_id: str
    full_name: str
    email: str
    department: str | None = None
    is_active: bool = True
    activity_known: bool = True  # Unknown activity must not overwrite an existing status.


class Connector(Protocol):
    """Provider connector protocol.

    Optional extension (deliberately not part of the required protocol so
    simple connectors can omit it): ``pop_warnings() -> list[str]`` returns and
    clears non-fatal warnings accumulated by the last fetch (e.g. a degraded
    provider endpoint). The sync engine reads it via ``getattr`` after the
    device phase and appends each warning to the sync run log.
    """

    provider: str

    def test_connection(self, settings: dict) -> tuple[bool, str]: ...

    def fetch_devices(self, settings: dict) -> Iterator[ExternalDevice]: ...

    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]: ...


#: Registry of available connectors; populated by the provider modules on import
#: (see app/integrations/__init__.py).
CONNECTORS: dict[str, Connector] = {}


# --- Shared mapping helpers -------------------------------------------------

_TABLET_HINTS = ("ipados", "ipad")
_MOBILE_PHONE_HINTS = ("iphone", "android")
_LAPTOP_HINTS = ("portable", "book", "macbook", "laptop", "notebook")
_DESKTOP_HINTS = ("desktop", "tower", "imac", "mac mini", "optiplex", "workstation")
#: "ios" as a standalone word only (matches "iOS 18.5", not "helios" or "bios").
_IOS_RE = re.compile(r"\bios\b")
_MAC_RE = re.compile(r"(?i)^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$")


def guess_category(*clues: str | None, default: str = "Laptop") -> str:
    """Simple, documented category heuristic shared by connectors.

    Clues (os/osFamily/model/name strings) are matched case-insensitively.
    Mobile devices are checked first — ipados/ipad -> "Tablet" (before the
    "ios" check so iPads whose os reports as iOS still land as tablets);
    iphone/android or a standalone "ios" word -> "Mobile Phone". Then
    portable/book/macbook/laptop/notebook -> "Laptop"; explicit desktop-ish
    clues (desktop/tower/imac/...) -> "Desktop"; everything else defaults to
    "Laptop".
    """
    text = " ".join(clue.lower() for clue in clues if clue)
    if any(hint in text for hint in _TABLET_HINTS):
        return "Tablet"
    if any(hint in text for hint in _MOBILE_PHONE_HINTS) or _IOS_RE.search(text):
        return "Mobile Phone"
    if any(hint in text for hint in _LAPTOP_HINTS):
        return "Laptop"
    if any(hint in text for hint in _DESKTOP_HINTS):
        return "Desktop"
    return default


def looks_like_mac(address: str | None) -> bool:
    return bool(address) and _MAC_RE.match(address) is not None


def parse_datetime(value: str | None) -> datetime | None:
    """Parse an ISO 8601 timestamp (tolerating a trailing Z); None when unparseable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def bytes_to_gb(value: object) -> float | None:
    """Convert a byte count to GB rounded to 1 decimal place; None when unknown."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return round(number / 1024**3, 1)


# --- Shared HTTP retry/backoff --------------------------------------------------

#: Statuses worth a bounded retry: rate limits and transient server errors.
RETRYABLE_STATUSES = (429, 500, 502, 503, 504)
RETRY_ATTEMPTS = 3  # total attempts including the first
RETRY_BACKOFF_SECONDS = 1.0
MAX_RETRY_DELAY_SECONDS = 10.0


def _retry_delay(response: httpx.Response | None, attempt: int) -> float:
    """Honor delta seconds or an HTTP date; otherwise use jittered backoff."""
    value = response.headers.get("Retry-After") if response is not None else None
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError, OSError):
                delay = -1
        if math.isfinite(delay) and delay >= 0:
            return delay
    backoff = min(RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1), MAX_RETRY_DELAY_SECONDS)
    return random.uniform(backoff / 2, backoff)


def get_with_retry(
    client: httpx.Client, url: str, *, before_attempt: Callable[[], None] | None = None,
    **kwargs: object,
) -> httpx.Response:
    """Retry transient GET failures. Defer long Retry-After waits instead of retrying early."""
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        if before_attempt:
            before_attempt()
        try:
            response = client.get(url, **kwargs)  # type: ignore[arg-type]
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            if attempt == RETRY_ATTEMPTS:
                raise
            delay = _retry_delay(None, attempt)
        else:
            if response.status_code not in RETRYABLE_STATUSES or attempt == RETRY_ATTEMPTS:
                return response
            delay = _retry_delay(response, attempt)
            if delay > MAX_RETRY_DELAY_SECONDS:
                return response
        time.sleep(delay)


# --- Settings encryption (Fernet keyed off the app SECRET_KEY) ---------------


def _fernet() -> Fernet:
    digest = hashlib.sha256(get_settings().secret_key.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_settings(settings: dict) -> str:
    """Encrypt an integration settings dict to an opaque string for storage."""
    return _fernet().encrypt(json.dumps(settings).encode()).decode()


def decrypt_settings(blob: str) -> dict:
    """Decrypt a stored settings blob; empty/blank blobs decode to {}."""
    if not blob or not blob.strip():
        return {}
    return json.loads(_fernet().decrypt(blob.encode()))
