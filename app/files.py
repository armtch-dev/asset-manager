"""Attachment file handling: content sniffing, streaming writes, thumbnails.

Where the bytes end up is the storage layer's business (app/storage.py): this
module only deals in backend-independent keys, which are what the DB stores.
"""

import hashlib
import logging
import uuid
from pathlib import Path

import puremagic
from fastapi import UploadFile
from PIL import Image

from app.config import get_settings
from app.errors import problem
from app.models import Attachment
from app.services.auth import Actor
from app.storage import get_storage

logger = logging.getLogger(__name__)

# mime type -> (stored extension, attachment kind)
ALLOWED_TYPES: dict[str, tuple[str, str]] = {
    "image/png": (".png", "image"),
    "image/jpeg": (".jpg", "image"),
    "image/webp": (".webp", "image"),
    "application/pdf": (".pdf", "pdf"),
}

_SNIFF_BYTES = 8192
_CHUNK_BYTES = 1024 * 1024
_THUMBNAIL_WIDTH = 400


def absolute_path(stored_path: str) -> Path:
    """Resolve a stored key to an absolute filesystem path (local backend only)."""
    return get_settings().files_dir / stored_path


def sniff_content_type(head: bytes) -> str | None:
    """Return the allowed mime type matching the magic bytes, or None."""
    try:
        matches = puremagic.magic_string(head)
    except (puremagic.PureError, ValueError):
        return None
    for match in matches:  # sorted by confidence, best first
        if match.mime_type in ALLOWED_TYPES:
            return match.mime_type
    return None


def _make_thumbnail(source: Path, key: str) -> str | None:
    """Write a WEBP thumbnail of `source` to `key`; return the key, or None on failure."""
    try:
        with get_storage().stage(key, content_type="image/webp") as staged:
            with Image.open(source) as image:
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA")
                image.thumbnail((_THUMBNAIL_WIDTH, _THUMBNAIL_WIDTH * 100))
                image.save(staged.file, "WEBP", quality=80)
            staged.flush()
    except Exception:  # noqa: BLE001 - thumbnails are best-effort, including uncertain S3 writes
        discard_uploads(key)
        return None
    return key


def save_upload(
    entity_type: str, entity_id: int, upload: UploadFile, doc_type: str, actor: Actor
) -> dict:
    """Validate and persist an upload; return Attachment column values."""
    settings = get_settings()
    storage = get_storage()
    max_bytes = settings.max_upload_mb * 1024 * 1024

    head = upload.file.read(_SNIFF_BYTES)
    content_type = sniff_content_type(head)
    if content_type is None:
        problem(
            415,
            "Unsupported file content. Allowed types: "
            + ", ".join(sorted(ALLOWED_TYPES)) + ".",
        )
    ext, kind = ALLOWED_TYPES[content_type]

    file_id = uuid.uuid4().hex
    stored_key = f"{entity_type}/{entity_id}/{file_id}{ext}"
    thumbnail_key = f"{entity_type}/{entity_id}/{file_id}.thumb.webp"

    hasher = hashlib.sha256()
    size = 0
    thumbnail_path = None
    upload.file.seek(0)
    try:
        with storage.stage(stored_key, content_type=content_type) as staged:
            while chunk := upload.file.read(_CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    problem(
                        413,
                        f"File exceeds the {settings.max_upload_mb} MB upload limit.",
                    )
                hasher.update(chunk)
                staged.write(chunk)
            staged.flush()
            if kind == "image":
                # Pillow needs a local file: read back the staged copy (the
                # destination itself locally, a temp spool for S3) before either
                # object is committed.
                thumbnail_path = _make_thumbnail(staged.path, thumbnail_key)
    except Exception:
        discard_uploads(stored_key, thumbnail_key)
        raise

    filename = (upload.filename or f"upload{ext}")[:255]
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "filename": filename,
        "stored_path": stored_key,
        "thumbnail_path": thumbnail_path,
        "content_type": content_type,
        "size_bytes": size,
        "sha256": hasher.hexdigest(),
        "kind": kind,
        "doc_type": doc_type,
        "uploaded_by": actor.label,
    }


def discard_uploads(*keys: str | None) -> None:
    """Best-effort failure cleanup; attempt every key without masking the upload error."""
    for key in keys:
        if key:
            try:
                get_storage().delete(key)
            except Exception:
                logger.exception("Failed to discard staged upload %s", key)


def delete_files(attachment: Attachment) -> None:
    """Remove the stored object and thumbnail, tolerating already-missing keys."""
    storage = get_storage()
    storage.delete(attachment.stored_path)
    if attachment.thumbnail_path:
        storage.delete(attachment.thumbnail_path)
