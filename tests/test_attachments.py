import hashlib
import io

from fastapi.testclient import TestClient
from PIL import Image

from app import files
from app.main import app
from app.models import Attachment
from tests.helpers import create_asset, create_license

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"trailer\n<< /Root 1 0 R >>\n"
    b"%%EOF\n"
)


def make_png(width: int = 800, height: int = 600) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, "PNG")
    return buffer.getvalue()


def upload(client, url: str, filename: str, content: bytes, content_type: str, **data):
    return client.post(url, files={"file": (filename, content, content_type)}, data=data)


def test_png_upload_and_thumbnail(admin_client):
    asset = create_asset(admin_client)
    png = make_png()
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", png, "image/png", doc_type="photo",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["filename"] == "photo.png"
    assert body["content_type"] == "image/png"
    assert body["kind"] == "image"
    assert body["doc_type"] == "photo"
    assert body["size_bytes"] == len(png)
    assert body["sha256"] == hashlib.sha256(png).hexdigest()
    assert "stored_path" not in body

    listing = admin_client.get(f"/api/v1/assets/{asset['id']}/attachments")
    assert listing.status_code == 200
    assert [a["id"] for a in listing.json()] == [body["id"]]

    thumb = admin_client.get(f"/api/v1/attachments/{body['id']}/thumbnail")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(thumb.content)) as image:
        assert image.format == "WEBP"
        assert image.width == 400
        assert image.height == 300  # aspect ratio preserved


def test_pdf_upload_and_inline_download(admin_client):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "invoice.pdf", MINIMAL_PDF, "application/pdf", doc_type="invoice",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "pdf"

    download = admin_client.get(f"/api/v1/attachments/{body['id']}/download")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/pdf"
    disposition = download.headers["content-disposition"]
    assert disposition.startswith("inline")
    assert "invoice.pdf" in disposition
    assert download.content == MINIMAL_PDF

    thumb = admin_client.get(f"/api/v1/attachments/{body['id']}/thumbnail")
    assert thumb.status_code == 404


def test_content_sniffing_rejects_fake_png(admin_client):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "notes.png", b"this is just plain text, not an image", "image/png",
    )
    assert response.status_code == 415


def test_upload_beyond_size_cap(admin_client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "max_upload_mb", 1)
    asset = create_asset(admin_client)
    oversized = make_png() + b"\0" * (2 * 1024 * 1024)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "big.png", oversized, "image/png",
    )
    assert response.status_code == 413


def test_unauthenticated_download(admin_client):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png",
    )
    attachment_id = response.json()["id"]
    anon = TestClient(app)
    assert anon.get(f"/api/v1/attachments/{attachment_id}/download").status_code == 401


def test_viewer_cannot_upload(admin_client, viewer_client):
    asset = create_asset(admin_client)
    response = upload(
        viewer_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png",
    )
    assert response.status_code == 403


def test_doc_type_validated_per_entity(admin_client):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "agreement.pdf", MINIMAL_PDF, "application/pdf", doc_type="agreement",
    )
    assert response.status_code == 422


def test_license_allows_single_agreement(admin_client):
    license_ = create_license(admin_client)
    url = f"/api/v1/licenses/{license_['id']}/attachments"
    first = upload(admin_client, url, "msa.pdf", MINIMAL_PDF, "application/pdf",
                   doc_type="agreement")
    assert first.status_code == 201, first.text
    second = upload(admin_client, url, "msa2.pdf", MINIMAL_PDF, "application/pdf",
                    doc_type="agreement")
    assert second.status_code == 409
    other = upload(admin_client, url, "invoice.pdf", MINIMAL_PDF, "application/pdf",
                   doc_type="invoice")
    assert other.status_code == 201


def test_delete_removes_row_and_files(admin_client, db):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png",
    )
    attachment_id = response.json()["id"]
    attachment = db.get(Attachment, attachment_id)
    stored = files.absolute_path(attachment.stored_path)
    thumbnail = files.absolute_path(attachment.thumbnail_path)
    assert stored.is_file() and thumbnail.is_file()

    deleted = admin_client.delete(f"/api/v1/attachments/{attachment_id}")
    assert deleted.status_code == 204
    assert not stored.exists()
    assert not thumbnail.exists()
    db.expire_all()
    assert db.get(Attachment, attachment_id) is None
    assert admin_client.get(f"/api/v1/attachments/{attachment_id}/download").status_code == 404


def test_upload_to_missing_or_deleted_asset(admin_client):
    response = upload(
        admin_client, "/api/v1/assets/999999/attachments", "photo.png", make_png(), "image/png"
    )
    assert response.status_code == 404

    asset = create_asset(admin_client)
    assert admin_client.delete(f"/api/v1/assets/{asset['id']}").status_code == 204
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png",
    )
    assert response.status_code == 404
