from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import Response

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.errors import problem
from app.schemas.attachments import AttachmentRead
from app.services import attachments as service
from app.storage import get_storage

router = APIRouter()

UploadFileParam = Annotated[UploadFile, File()]
DocTypeParam = Annotated[str, Form()]


@router.post("/assets/{asset_id}/attachments", response_model=AttachmentRead, status_code=201)
def upload_asset_attachment(
    asset_id: int,
    db: DbSession,
    actor: AdminActor,
    file: UploadFileParam,
    doc_type: DocTypeParam = "other",
) -> AttachmentRead:
    attachment = service.create_attachment(db, "asset", asset_id, file, doc_type, actor)
    return AttachmentRead.model_validate(attachment)


@router.post("/licenses/{license_id}/attachments", response_model=AttachmentRead, status_code=201)
def upload_license_attachment(
    license_id: int,
    db: DbSession,
    actor: AdminActor,
    file: UploadFileParam,
    doc_type: DocTypeParam = "other",
) -> AttachmentRead:
    attachment = service.create_attachment(db, "license", license_id, file, doc_type, actor)
    return AttachmentRead.model_validate(attachment)


@router.get("/assets/{asset_id}/attachments", response_model=list[AttachmentRead])
def list_asset_attachments(
    asset_id: int, db: DbSession, actor: CurrentActor
) -> list[AttachmentRead]:
    items = service.list_for_entity(db, "asset", asset_id)
    return [AttachmentRead.model_validate(a) for a in items]


@router.get("/licenses/{license_id}/attachments", response_model=list[AttachmentRead])
def list_license_attachments(
    license_id: int, db: DbSession, actor: CurrentActor
) -> list[AttachmentRead]:
    items = service.list_for_entity(db, "license", license_id)
    return [AttachmentRead.model_validate(a) for a in items]


# Both routes serve through the app (local file or proxied object stream) so
# access stays behind the same auth check and the bucket can remain private.
def _serve_stored_file(attachment_id: int, db: DbSession, *, disposition: str) -> Response:
    attachment = service.get_attachment(db, attachment_id)
    storage = get_storage()
    if not storage.exists(attachment.stored_path):
        problem(404, f"Stored file for attachment {attachment_id} is missing.")
    return storage.response(
        attachment.stored_path,
        media_type=attachment.content_type,
        filename=attachment.filename,
        disposition=disposition,
    )


@router.get("/attachments/{attachment_id}/download")
def download_attachment(attachment_id: int, db: DbSession, actor: CurrentActor) -> Response:
    return _serve_stored_file(attachment_id, db, disposition="inline")


# Dedicated endpoint for the in-page preview lightbox: `<img>`/`<iframe>` embeds
# need a URL that is *guaranteed* inline regardless of what `/download` does,
# so the front end never has to depend on that route's disposition staying
# put. Same bytes, same auth, same 404 behavior as `/download` — only the
# name (and the contract it promises) differs.
@router.get("/attachments/{attachment_id}/preview")
def preview_attachment(attachment_id: int, db: DbSession, actor: CurrentActor) -> Response:
    return _serve_stored_file(attachment_id, db, disposition="inline")


@router.get("/attachments/{attachment_id}/thumbnail")
def attachment_thumbnail(attachment_id: int, db: DbSession, actor: CurrentActor) -> Response:
    attachment = service.get_attachment(db, attachment_id)
    if attachment.thumbnail_path is None:
        problem(404, f"Attachment {attachment_id} has no thumbnail.")
    storage = get_storage()
    if not storage.exists(attachment.thumbnail_path):
        problem(404, f"Thumbnail for attachment {attachment_id} is missing.")
    return storage.response(attachment.thumbnail_path, media_type="image/webp")


@router.delete("/attachments/{attachment_id}", status_code=204)
def delete_attachment(attachment_id: int, db: DbSession, actor: AdminActor) -> None:
    service.delete_attachment(db, attachment_id, actor)
