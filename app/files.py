"""Attachment file storage: content sniffing, streaming writes, thumbnails."""

import hashlib
import uuid
from pathlib import Path

import puremagic
from fastapi import UploadFile
from PIL import Image

from app.config import get_settings
from app.errors import problem
from app.models import Attachment
from app.services.auth import Actor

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
    """Resolve a stored (files_dir-relative) path to an absolute filesystem path."""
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


def _make_thumbnail(source: Path, dest: Path) -> str | None:
    try:
        with Image.open(source) as image:
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA")
            image.thumbnail((_THUMBNAIL_WIDTH, _THUMBNAIL_WIDTH * 100))
            image.save(dest, "WEBP", quality=80)
    except Exception:
        dest.unlink(missing_ok=True)
        return None
    return str(dest.relative_to(get_settings().files_dir))


def save_upload(
    entity_type: str, entity_id: int, upload: UploadFile, doc_type: str, actor: Actor
) -> dict:
    """Validate and persist an upload; return Attachment column values."""
    settings = get_settings()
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

    target_dir = settings.files_dir / entity_type / str(entity_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex
    stored = target_dir / f"{file_id}{ext}"

    hasher = hashlib.sha256()
    size = 0
    upload.file.seek(0)
    try:
        with stored.open("wb") as out:
            while chunk := upload.file.read(_CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    problem(
                        413,
                        f"File exceeds the {settings.max_upload_mb} MB upload limit.",
                    )
                hasher.update(chunk)
                out.write(chunk)
        thumbnail_path = None
        if kind == "image":
            thumbnail_path = _make_thumbnail(stored, target_dir / f"{file_id}.thumb.webp")
    except Exception:
        stored.unlink(missing_ok=True)
        raise

    filename = (upload.filename or f"upload{ext}")[:255]
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "filename": filename,
        "stored_path": str(stored.relative_to(settings.files_dir)),
        "thumbnail_path": thumbnail_path,
        "content_type": content_type,
        "size_bytes": size,
        "sha256": hasher.hexdigest(),
        "kind": kind,
        "doc_type": doc_type,
        "uploaded_by": actor.label,
    }


def delete_files(attachment: Attachment) -> None:
    """Remove the stored file and thumbnail, tolerating already-missing files."""
    absolute_path(attachment.stored_path).unlink(missing_ok=True)
    if attachment.thumbnail_path:
        absolute_path(attachment.thumbnail_path).unlink(missing_ok=True)
