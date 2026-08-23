"""Attachment object storage: local filesystem (default) or S3-compatible.

Storage keys are backend-independent, `files_dir`-relative POSIX paths
("asset/12/<uuid>.png"). They are what lands in `Attachment.stored_path` /
`Attachment.thumbnail_path`, so the very same database works against either
backend. Switching backends does NOT migrate existing files — the operator has
to copy `$DATA_DIR/files` into (or out of) the bucket themselves.

Writes go through `stage()`: a context manager yielding a local scratch file
that is committed to the key when the block exits cleanly and discarded when it
raises. Locally the scratch file *is* the destination (no copy); for S3 it is a
temp file uploaded with `put_object` on commit. Either way Pillow gets a real
local path to read/write thumbnails from, and a failed upload leaves nothing
behind.
"""

import logging
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from fastapi.responses import FileResponse, Response, StreamingResponse

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_STREAM_CHUNK_BYTES = 1024 * 1024
# Object-missing signals from S3/B2: HeadObject answers 404/"NotFound",
# GetObject answers "NoSuchKey".
_MISSING_CODES = {"404", "NotFound", "NoSuchKey"}


class StagedFile:
    """A local scratch file being filled before it is committed to a key."""

    def __init__(self, path: Path, handle: BinaryIO) -> None:
        self.path = path
        self.file = handle

    def write(self, chunk: bytes) -> int:
        return self.file.write(chunk)

    def flush(self) -> None:
        self.file.flush()


def content_disposition(disposition: str, filename: str | None) -> str | None:
    """Build a Content-Disposition header value the way Starlette's FileResponse does."""
    if filename is None:
        return None
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{filename}"'


class Storage:
    """Minimal object-store interface used by attachment handling."""

    backend = "local"

    @contextmanager
    def stage(self, key: str, content_type: str | None = None) -> Iterator[StagedFile]:
        raise NotImplementedError

    def exists(self, key: str) -> bool:
        raise NotImplementedError

    def open(self, key: str) -> Iterator[bytes]:
        """Yield the object's bytes; raise FileNotFoundError when the key is gone."""
        raise NotImplementedError

    def delete(self, key: str) -> None:
        """Remove the key, tolerating an already-missing object."""
        raise NotImplementedError

    def response(
        self,
        key: str,
        *,
        media_type: str,
        filename: str | None = None,
        disposition: str = "inline",
    ) -> Response:
        raise NotImplementedError

    def check_health(self) -> None:
        """Cheap reachability probe. Raises when the backend is unusable."""
        return


class LocalStorage(Storage):
    """Files on disk under `$DATA_DIR/files` — the historical default."""

    backend = "local"

    def __init__(self, root: Path) -> None:
        self.root = root

    def path_for(self, key: str) -> Path:
        return self.root / key

    @contextmanager
    def stage(self, key: str, content_type: str | None = None) -> Iterator[StagedFile]:
        path = self.path_for(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("wb")
        try:
            yield StagedFile(path, handle)
            handle.flush()
        except BaseException:
            handle.close()
            path.unlink(missing_ok=True)
            raise
        finally:
            handle.close()

    def exists(self, key: str) -> bool:
        return self.path_for(key).is_file()

    def open(self, key: str) -> Iterator[bytes]:
        handle = self.path_for(key).open("rb")  # FileNotFoundError when missing

        def stream() -> Iterator[bytes]:
            with handle:
                while chunk := handle.read(_STREAM_CHUNK_BYTES):
                    yield chunk

        return stream()

    def delete(self, key: str) -> None:
        self.path_for(key).unlink(missing_ok=True)

    def response(
        self,
        key: str,
        *,
        media_type: str,
        filename: str | None = None,
        disposition: str = "inline",
    ) -> Response:
        path = self.path_for(key)
        # Stat before FileResponse so a missing file surfaces as the same
        # FileNotFoundError the S3 backend raises for a missing key — one
        # exception shape for the app-wide 404 handler. (Starlette's own
        # missing-file RuntimeError is not convertible.)
        if not path.is_file():
            raise FileNotFoundError(path)
        kwargs: dict[str, Any] = {"media_type": media_type}
        if filename is not None:
            kwargs["filename"] = filename
            kwargs["content_disposition_type"] = disposition
        return FileResponse(path, **kwargs)


def _is_missing(exc: Exception) -> bool:
    """True when a botocore ClientError means "no such object"."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str(response.get("Error", {}).get("Code", ""))
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in _MISSING_CODES or status == 404


def _iter_body(body: Any) -> Iterator[bytes]:
    """Stream a boto3 StreamingBody (or any read()-able) in chunks."""
    try:
        iter_chunks = getattr(body, "iter_chunks", None)
        if iter_chunks is not None:
            yield from iter_chunks(_STREAM_CHUNK_BYTES)
        else:
            while chunk := body.read(_STREAM_CHUNK_BYTES):
                yield chunk
    finally:
        close = getattr(body, "close", None)
        if close is not None:
            close()


# --- backend health --------------------------------------------------------
#
# `get_storage_health()` is a Jinja global rendered on every page (base.html
# shows an admin-only banner when S3 is down), so it must never make a network
# call inline: it returns the cached verdict immediately and, when the cache is
# stale, kicks off a single background probe — the same shape as
# app/services/updates.py. Real S3 failures (a 403 on upload, a connection
# error on download) short-circuit the TTL by marking the cache unhealthy on
# the spot, so the banner appears with the first broken upload rather than up
# to HEALTH_TTL_SECONDS later.
#
# Testing escape hatches (mirroring updates.py): `_start_health_refresh` is a
# module-level indirection tests monkeypatch to run `_refresh_health()` inline,
# and `_health` is a plain dict tests read/reset directly (`set_storage()` also
# resets it, since a swapped backend invalidates the old verdict).

HEALTH_TTL_SECONDS = 5 * 60
_ERROR_MAX_CHARS = 300

_health_lock = threading.Lock()
_health: dict = {"healthy": True, "error": None, "checked_at": 0.0, "refreshing": False}


def _default_health() -> dict:
    return {"healthy": True, "error": None, "checked_at": 0.0, "refreshing": False}


def reset_storage_health() -> None:
    """Forget the cached verdict (backend swap / test seam)."""
    with _health_lock:
        _health.update(_default_health())


def mark_storage_healthy() -> None:
    """Record a successful backend operation as evidence of health."""
    with _health_lock:
        _health["healthy"] = True
        _health["error"] = None
        _health["checked_at"] = time.time()


def mark_storage_unhealthy(exc: BaseException) -> None:
    """Record a failed backend operation so the banner shows up immediately."""
    message = str(exc).strip() or exc.__class__.__name__
    with _health_lock:
        _health["healthy"] = False
        _health["error"] = message[:_ERROR_MAX_CHARS]
        _health["checked_at"] = time.time()


def _refresh_health() -> None:
    """Probe the backend and update the cache. Runs off the request path."""
    try:
        get_storage().check_health()
    except Exception as exc:  # noqa: BLE001 - any failure is an unhealthy backend
        mark_storage_unhealthy(exc)
    else:
        mark_storage_healthy()
    finally:
        with _health_lock:
            _health["refreshing"] = False


def _start_health_refresh() -> None:
    threading.Thread(target=_refresh_health, daemon=True, name="storage-health").start()


def get_storage_health() -> dict:
    """Cheap, cache-only read used on every page render.

    Returns ``{"backend": "local"|"s3", "healthy": bool, "error": str | None,
    "checked_at": float | None}``. The local backend is always healthy (it is
    the container's own filesystem); ``checked_at`` is None until an S3 probe
    or a real operation has produced a verdict.
    """
    storage = get_storage()
    if storage.backend != "s3":
        return {"backend": storage.backend, "healthy": True, "error": None, "checked_at": None}

    now = time.time()
    should_start = False
    with _health_lock:
        stale = (now - _health["checked_at"]) > HEALTH_TTL_SECONDS
        if stale and not _health["refreshing"]:
            _health["refreshing"] = True
            should_start = True
        healthy = _health["healthy"]
        error = _health["error"]
        checked_at = _health["checked_at"]

    if should_start:
        _start_health_refresh()

    return {
        "backend": "s3",
        "healthy": healthy,
        "error": error,
        "checked_at": checked_at or None,
    }


class S3Storage(Storage):
    """Objects in an S3-compatible bucket (AWS S3, Backblaze B2, MinIO, ...).

    The client is injected so tests can drive this with an in-memory fake; in
    production `build_storage()` hands it a boto3 client whose `endpoint_url`
    points at the provider (that is the only thing B2 needs beyond credentials).
    """

    backend = "s3"

    def __init__(self, client: Any, bucket: str, prefix: str = "") -> None:
        self.client = client
        self.bucket = bucket
        trimmed = prefix.strip("/")
        self.prefix = f"{trimmed}/" if trimmed else ""

    def object_key(self, key: str) -> str:
        return f"{self.prefix}{key}"

    def _call(self, operation: str, **kwargs: Any) -> Any:
        """Run a client operation, keeping the cached health verdict current.

        A "no such object" error says nothing about the backend's reachability;
        anything else (403, DNS failure, timeout) is a real outage, so the
        cache is marked unhealthy on the spot and the admin banner shows up
        without waiting for the next probe.
        """
        try:
            result = getattr(self.client, operation)(**kwargs)
        except Exception as exc:
            if not _is_missing(exc):
                mark_storage_unhealthy(exc)
            raise
        mark_storage_healthy()
        return result

    def check_health(self) -> None:
        """HeadBucket: one cheap authenticated round-trip, no object listing."""
        self.client.head_bucket(Bucket=self.bucket)

    @contextmanager
    def stage(self, key: str, content_type: str | None = None) -> Iterator[StagedFile]:
        handle = tempfile.NamedTemporaryFile(prefix="asset-upload-", delete=False)  # noqa: SIM115
        path = Path(handle.name)
        try:
            yield StagedFile(path, handle)
            handle.flush()
            handle.seek(0)
            extra = {"ContentType": content_type} if content_type else {}
            self._call(
                "put_object", Bucket=self.bucket, Key=self.object_key(key), Body=handle, **extra
            )
        finally:
            handle.close()
            path.unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        try:
            self._call("head_object", Bucket=self.bucket, Key=self.object_key(key))
        except Exception as exc:
            if _is_missing(exc):
                return False
            raise
        return True

    def _get_object(self, key: str) -> dict:
        try:
            return self._call("get_object", Bucket=self.bucket, Key=self.object_key(key))
        except Exception as exc:
            if _is_missing(exc):
                raise FileNotFoundError(self.object_key(key)) from exc
            raise

    def open(self, key: str) -> Iterator[bytes]:
        return _iter_body(self._get_object(key)["Body"])

    def delete(self, key: str) -> None:
        try:
            self._call("delete_object", Bucket=self.bucket, Key=self.object_key(key))
        except Exception as exc:  # deleting a missing key is a no-op, not an error
            if not _is_missing(exc):
                raise

    def response(
        self,
        key: str,
        *,
        media_type: str,
        filename: str | None = None,
        disposition: str = "inline",
    ) -> Response:
        # The object is fetched eagerly so a missing key surfaces before the
        # response starts streaming; the bucket itself can stay private since
        # every byte is proxied through the (authenticated) app.
        body = self._get_object(key)["Body"]
        headers = {}
        value = content_disposition(disposition, filename)
        if value is not None:
            headers["content-disposition"] = value
        return StreamingResponse(_iter_body(body), media_type=media_type, headers=headers)


def build_client(settings: Settings) -> Any:
    """Create the boto3 S3 client (imported lazily: local mode never needs boto3)."""
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url or None,
        region_name=settings.s3_region or None,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
    )


def build_storage(settings: Settings, client: Any | None = None) -> Storage:
    """Pick the backend for these settings; `client` overrides the boto3 one (tests)."""
    if settings.storage_backend == "s3":
        return S3Storage(
            client if client is not None else build_client(settings),
            settings.s3_bucket,
            settings.s3_prefix,
        )
    return LocalStorage(settings.files_dir)


_storage: Storage | None = None


def get_storage() -> Storage:
    """The process-wide storage backend (built once from settings)."""
    global _storage
    if _storage is None:
        _storage = build_storage(get_settings())
    return _storage


def set_storage(storage: Storage | None) -> None:
    """Override (or, with None, reset) the cached backend — test seam."""
    global _storage
    _storage = storage
    reset_storage_health()  # the previous backend's verdict says nothing about this one
