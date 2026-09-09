import logging

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import files
from app.errors import problem
from app.models import Asset, Attachment, License
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

DOC_TYPES = {
    "asset": ("photo", "invoice", "other"),
    "license": ("agreement", "invoice", "other"),
}
_PARENT_MODELS = {"asset": Asset, "license": License}
logger = logging.getLogger(__name__)


def _validate_parent(db: Session, entity_type: str, entity_id: int) -> None:
    parent = db.get(_PARENT_MODELS[entity_type], entity_id)
    if parent is None or parent.deleted_at is not None:
        problem(404, f"{entity_type.capitalize()} {entity_id} not found.")


def _validate_doc_type(db: Session, entity_type: str, entity_id: int, doc_type: str) -> None:
    allowed = DOC_TYPES[entity_type]
    if doc_type not in allowed:
        problem(
            422,
            f"doc_type must be one of {', '.join(allowed)} for {entity_type} attachments.",
        )
    if entity_type == "license" and doc_type == "agreement":
        existing = db.scalar(
            select(Attachment.id).where(
                Attachment.entity_type == "license",
                Attachment.entity_id == entity_id,
                Attachment.doc_type == "agreement",
            )
        )
        if existing is not None:
            problem(409, f"License {entity_id} already has an agreement attachment.")


def create_attachment(
    db: Session,
    entity_type: str,
    entity_id: int,
    upload: UploadFile,
    doc_type: str,
    actor: Actor,
) -> Attachment:
    _validate_parent(db, entity_type, entity_id)
    _validate_doc_type(db, entity_type, entity_id, doc_type)
    fields = files.save_upload(entity_type, entity_id, upload, doc_type, actor)
    try:
        attachment = Attachment(**fields)
        db.add(attachment)
        db.flush()
        write_audit(
            db, actor, "create", "attachment", attachment.id,
            build_diff({}, {
                "entity_type": entity_type,
                "entity_id": entity_id,
                "filename": attachment.filename,
                "doc_type": attachment.doc_type,
                "sha256": attachment.sha256,
            }),
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            logger.exception("Failed to roll back attachment upload")
        files.discard_uploads(fields["stored_path"], fields["thumbnail_path"])
        raise
    return attachment


def list_for_entity(db: Session, entity_type: str, entity_id: int) -> list[Attachment]:
    _validate_parent(db, entity_type, entity_id)
    stmt = (
        select(Attachment)
        .where(Attachment.entity_type == entity_type, Attachment.entity_id == entity_id)
        .order_by(Attachment.id)
    )
    return list(db.scalars(stmt).all())


def get_attachment(db: Session, attachment_id: int) -> Attachment:
    attachment = db.get(Attachment, attachment_id)
    if attachment is None:
        problem(404, f"Attachment {attachment_id} not found.")
    return attachment


def delete_attachment(db: Session, attachment_id: int, actor: Actor) -> None:
    attachment = get_attachment(db, attachment_id)
    write_audit(
        db, actor, "delete", "attachment", attachment.id,
        build_diff({
            "entity_type": attachment.entity_type,
            "entity_id": attachment.entity_id,
            "filename": attachment.filename,
            "doc_type": attachment.doc_type,
        }, {}),
    )
    db.delete(attachment)
    db.commit()
    files.delete_files(attachment)
