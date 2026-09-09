"""Per-instance branding assets — currently just the QR label centre logo.

Where the file lives
--------------------
The logo is written straight to ``DATA_DIR/branding/qr-logo.svg`` with plain
filesystem calls rather than through the attachment storage seam
(``app/storage.py``). Attachments are *user content* an operator may legitimately
want to park in an S3 bucket; the label logo is *instance configuration* that has
to be readable on every label render, so it belongs next to the database. Keeping
it local means an S3-backed deployment does not turn label rendering into a bucket
round trip (nor break when the bucket is unreachable), and a `DATA_DIR` backup
captures the branding along with the DB.

Sanitisation
------------
SVG is an XML document that browsers will happily execute scripts from, so an
upload is only stored after a strict **deny-list scan of the raw text**:

* ``<script>`` / ``<foreignObject>`` / ``<iframe|embed|object>`` elements,
* ``javascript:`` URLs and ``on*=`` event-handler attributes,
* DTD entity declarations (``<!ENTITY``, the XXE / billion-laughs vector),
* any ``href`` / ``xlink:href`` that is not a local ``#fragment`` or a
  ``data:image/…`` URI — that rejects ``http(s)://``, ``file://`` and friends
  (no phone-home, no external content) while still allowing the common
  "vector wrapper around an embedded raster" export. ``data:image/svg+xml`` is
  excluded from the allowance because a nested SVG can smuggle everything above.

A regex deny-list (rather than a parse-and-rebuild allow-list) is deliberate at
this size: the file is a ≤512 KB operator-supplied logo uploaded by an admin, it
is never inlined into a page (the label references it with ``<img src=…>``, which
already blocks script execution), and the serving route adds
``Content-Security-Policy: default-src 'none'`` on top. The scan is the innermost
of those three layers, not the only one — so a pattern-level miss is not a single
point of failure, and we avoid shipping a full SVG sanitiser (or a new dependency)
for one file per instance.
"""

import logging
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import problem
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

LOGO_FILENAME = "qr-logo.svg"
MAX_LOGO_KB = 512
MAX_LOGO_BYTES = MAX_LOGO_KB * 1024
logger = logging.getLogger(__name__)

#: Elements/attributes that must never appear in a stored logo.
_FORBIDDEN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<\s*script", re.IGNORECASE), "a <script> element"),
    (re.compile(r"<\s*foreignObject", re.IGNORECASE), "a <foreignObject> element"),
    (re.compile(r"<\s*(?:iframe|embed|object)\b", re.IGNORECASE), "an embedded-content element"),
    (re.compile(r"<\s*!\s*ENTITY", re.IGNORECASE), "a DTD entity declaration"),
    (re.compile(r"javascript\s*:", re.IGNORECASE), "a javascript: URL"),
    (re.compile(r"[\s/\"']on[a-z]+\s*=", re.IGNORECASE), "an on*= event handler attribute"),
)

#: ``href`` / ``xlink:href`` attribute values, quoted (XML always quotes them).
_HREF = re.compile(r"(?:xlink\s*:\s*)?href\s*=\s*([\"'])(.*?)\1", re.IGNORECASE | re.DOTALL)


def branding_dir() -> Path:
    return get_settings().data_dir / "branding"


def logo_path() -> Path:
    return branding_dir() / LOGO_FILENAME


def has_logo() -> bool:
    return logo_path().is_file()


def load_logo() -> bytes | None:
    """The stored logo's bytes, or None when this instance has no logo."""
    path = logo_path()
    try:
        return path.read_bytes()
    except OSError:
        return None


def logo_info() -> dict | None:
    """Size/mtime of the stored logo for the admin surface, or None."""
    path = logo_path()
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "size_bytes": stat.st_size,
        "updated_at": datetime.fromtimestamp(stat.st_mtime, UTC),
    }


def _href_is_safe(value: str) -> bool:
    """Local fragments and embedded raster data URIs only (see module docstring)."""
    href = value.strip().replace("\n", "").replace("\r", "").replace("\t", "")
    if not href or href.startswith("#"):
        return True
    lowered = href.lower()
    return lowered.startswith("data:image/") and not lowered.startswith("data:image/svg")


def sanitize_svg(raw: bytes, filename: str = "") -> str:
    """Validate an uploaded SVG, returning its text; raise a problem otherwise.

    "Sanitise" here means *reject*, not rewrite: a logo that trips the deny-list
    is refused with a message naming what tripped it, so the operator fixes the
    export instead of silently getting a mangled file.
    """
    if filename and not filename.lower().endswith(".svg"):
        problem(415, "The label logo must be an .svg file.")
    if not raw.strip():
        problem(422, "The uploaded file is empty.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        problem(415, "The label logo must be a UTF-8 encoded .svg file.")
    if "<svg" not in text.lower():
        problem(415, "The uploaded file does not look like an SVG document.")
    for pattern, description in _FORBIDDEN:
        if pattern.search(text):
            problem(422, f"The SVG was rejected: it contains {description}. "
                         "Export a flattened, script-free SVG and try again.")
    for _quote, value in _HREF.findall(text):
        if not _href_is_safe(value):
            problem(422, "The SVG was rejected: it references external content "
                         f"({value.strip()[:60]!r}). Only embedded data:image/… "
                         "references and local #fragments are allowed.")
    return text


def save_logo(db: Session, upload: UploadFile, actor: Actor) -> int:
    """Sanitise and store the uploaded logo; return the number of bytes written."""
    # One read with a one-byte overshoot: the cap is small enough that streaming
    # buys nothing, and the overshoot is what distinguishes "exactly at the cap".
    raw = upload.file.read(MAX_LOGO_BYTES + 1)
    if len(raw) > MAX_LOGO_BYTES:
        problem(413, f"The label logo must be {MAX_LOGO_KB} KB or smaller.")
    text = sanitize_svg(raw, upload.filename or "")

    path = logo_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    replacing = path.is_file()
    # Write-then-rename so a concurrent label render never sees a half-written
    # file. The rename happens AFTER the commit: if the DB write fails, the
    # previous logo stays in place and only the temp file is discarded.
    temp = path.with_name(f".{LOGO_FILENAME}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        write_audit(
            db, actor, "update" if replacing else "create", "branding", None,
            build_diff({}, {
                "asset": "qr_label_logo",
                "filename": (upload.filename or LOGO_FILENAME)[:255],
                "size_bytes": len(raw),
            }),
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            logger.exception("Failed to roll back branding upload")
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            logger.exception("Failed to discard staged logo %s", temp)
        raise
    os.replace(temp, path)
    return len(raw)


def delete_logo(db: Session, actor: Actor) -> bool:
    """Remove the stored logo; return False when there was nothing to remove."""
    path = logo_path()
    if not path.is_file():
        return False
    path.unlink()
    write_audit(
        db, actor, "delete", "branding", None,
        build_diff({"asset": "qr_label_logo"}, {}),
    )
    db.commit()
    return True
