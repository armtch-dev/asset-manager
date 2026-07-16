"""Update check against the GitHub Releases API.

``get_update_status()`` is called from ``base.html`` on *every* page render (via
a Jinja global), so it must be cheap: results are cached in-process for
``CACHE_TTL_SECONDS`` behind a lock, and the HTTP fetch never runs inline in a
request. On a cold or stale cache the cached (possibly ``"unknown"``) value is
returned immediately and a single background daemon thread is kicked off to
refresh it (single-flight: ``_cache["refreshing"]`` prevents stacking
refreshes while one is already in flight).

The repo is private, so the default endpoint needs a token
(``settings.update_check_token``, sent as ``Authorization: Bearer <token>``);
without one (or on any HTTP/network failure) the state degrades to
``"unknown"`` rather than raising or spamming logs — at most one warning is
logged per process (``_warned``).

Testing escape hatches
    - ``_start_refresh`` is a module-level indirection around spawning the
      background thread; tests monkeypatch it to run ``_refresh()`` inline.
    - ``_cache`` is a plain module-global dict; tests reset it directly
      between cases instead of restarting the process.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 12 * 60 * 60  # 12h
FETCH_TIMEOUT = 5.0

_BASE_DIR = Path(__file__).resolve().parent.parent.parent

_lock = threading.Lock()
_cache: dict = {"latest": None, "state": "unknown", "checked_at": 0.0, "refreshing": False}
_warned = False


def _current_version() -> str:
    version_file = _BASE_DIR / "VERSION"
    return version_file.read_text().strip() if version_file.exists() else "0.0.0"


def _parse_version(tag: str | None) -> tuple[int, ...] | None:
    """Parse a semver-ish tag ('v0.3.1', '0.3.1') into an int tuple; else None."""
    if not tag or not isinstance(tag, str):
        return None
    text = tag.strip()
    if text.lower().startswith("v"):
        text = text[1:]
    if not text:
        return None
    parts = text.split(".")
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None


def _compare(current: str, latest: str) -> str:
    """"up_to_date" / "update_available" / "unknown" (unparseable either side)."""
    current_v = _parse_version(current)
    latest_v = _parse_version(latest)
    if current_v is None or latest_v is None:
        return "unknown"
    return "update_available" if latest_v > current_v else "up_to_date"


def _warn_once(message: str, *args: object) -> None:
    global _warned
    if not _warned:
        _warned = True
        logger.warning(message, *args)


def _fetch_latest_tag() -> str | None:
    """GET the release endpoint and return ``tag_name``, or None. Never raises."""
    settings = get_settings()
    headers = {"Accept": "application/vnd.github+json"}
    if settings.update_check_token:
        headers["Authorization"] = f"Bearer {settings.update_check_token}"
    try:
        response = httpx.get(settings.update_check_url, headers=headers, timeout=FETCH_TIMEOUT)
    except httpx.HTTPError as exc:
        _warn_once("Update check request failed: %s", exc)
        return None
    if response.status_code != 200:
        _warn_once(
            "Update check: %s returned HTTP %s", settings.update_check_url, response.status_code
        )
        return None
    try:
        tag = response.json().get("tag_name")
    except ValueError:
        _warn_once("Update check: response was not valid JSON")
        return None
    if not tag:
        _warn_once("Update check: response missing tag_name")
        return None
    return tag


def _refresh() -> None:
    """Fetch the latest release and update the cache. Runs off the request path."""
    try:
        latest = _fetch_latest_tag()
        with _lock:
            _cache["checked_at"] = time.time()
            if latest is not None:
                _cache["latest"] = latest
            _cache["state"] = (
                _compare(_current_version(), _cache["latest"])
                if _cache["latest"] is not None
                else "unknown"
            )
    except Exception:  # noqa: BLE001 - a background refresh must never crash the app
        logger.exception("Update check refresh failed")
    finally:
        with _lock:
            _cache["refreshing"] = False


def _start_refresh() -> None:
    threading.Thread(target=_refresh, daemon=True, name="update-check").start()


def refresh_update_status() -> None:
    """Synchronous refresh entry point for the daily scheduler job."""
    if not get_settings().update_check:
        return
    with _lock:
        if _cache["refreshing"]:
            return
        _cache["refreshing"] = True
    _refresh()


def get_update_status() -> dict:
    """Cheap, cache-only read used on every page render.

    Returns ``{"current": str, "latest": str | None, "state": str}`` where
    ``state`` is one of ``"up_to_date"``, ``"update_available"``, ``"unknown"``.
    """
    current = _current_version()
    settings = get_settings()
    if not settings.update_check:
        return {"current": current, "latest": None, "state": "unknown"}

    now = time.time()
    should_start = False
    with _lock:
        stale = (now - _cache["checked_at"]) > CACHE_TTL_SECONDS
        if stale and not _cache["refreshing"]:
            _cache["refreshing"] = True
            should_start = True
        latest = _cache["latest"]
        state = _cache["state"]

    if should_start:
        _start_refresh()

    return {"current": current, "latest": latest, "state": state}
