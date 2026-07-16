from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import FileResponse

from app import files
from app.api.deps import AdminActor, CurrentActor, DbSession
from app.errors import problem
from app.schemas.attachments import AttachmentRead
from app.services import attachments as service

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


@router.get("/attachments/{attachment_id}/download")
def download_attachment(attachment_id: int, db: DbSession, actor: CurrentActor) -> FileResponse:
    attachment = service.get_attachment(db, attachment_id)
    path = files.absolute_path(attachment.stored_path)
    if not path.is_file():
        problem(404, f"Stored file for attachment {attachment_id} is missing.")
    return FileResponse(
        path,
        media_type=attachment.content_type,
        filename=attachment.filename,
        content_disposition_type="inline",
    )


@router.get("/attachments/{attachment_id}/thumbnail")
def attachment_thumbnail(attachment_id: int, db: DbSession, actor: CurrentActor) -> FileResponse:
    attachment = service.get_attachment(db, attachment_id)
    if attachment.thumbnail_path is None:
        problem(404, f"Attachment {attachment_id} has no thumbnail.")
    path = files.absolute_path(attachment.thumbnail_path)
    if not path.is_file():
        problem(404, f"Thumbnail for attachment {attachment_id} is missing.")
    return FileResponse(path, media_type="image/webp")


@router.delete("/attachments/{attachment_id}", status_code=204)
def delete_attachment(attachment_id: int, db: DbSession, actor: AdminActor) -> None:
    service.delete_attachment(db, attachment_id, actor)
