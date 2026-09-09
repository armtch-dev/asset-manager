import io
from pathlib import Path

import pytest
from fastapi import UploadFile
from sqlalchemy import select

from app import files, storage
from app.config import get_settings
from app.models import Attachment, AuditLog
from app.services import attachments, branding
from app.services.auth import Actor
from tests.helpers import create_asset
from tests.test_attachments import make_png
from tests.test_branding import SAFE_SVG
from tests.test_storage import BUCKET, FakeS3Client

ACTOR = Actor(kind="user", id=1, label="admin", role="admin")


@pytest.mark.parametrize("failure", ["flush", "audit", "commit"])
def test_attachment_metadata_failure_removes_upload(admin_client, db, tmp_path, monkeypatch, failure):
    asset = create_asset(admin_client)
    monkeypatch.setattr(storage, "_storage", storage.LocalStorage(tmp_path))
    flush = db.flush

    def fail(*args, **kwargs):
        if failure == "flush" and not any(isinstance(row, Attachment) for row in db.new):
            return flush(*args, **kwargs)
        raise RuntimeError("metadata failed")

    with monkeypatch.context() as patch:
        patch.setattr(attachments if failure == "audit" else db,
                      "write_audit" if failure == "audit" else failure, fail)
        with pytest.raises(RuntimeError, match="metadata failed"):
            attachments.create_attachment(db, "asset", asset["id"],
                                          UploadFile(io.BytesIO(make_png()), filename="photo.png"),
                                          "photo", ACTOR)
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]
    assert db.scalar(select(Attachment)) is None
    assert db.scalar(select(AuditLog).where(AuditLog.entity_type == "attachment")) is None


@pytest.mark.parametrize("failed_key", [".png", ".thumb.webp"])
def test_uncertain_storage_write_discards_objects(monkeypatch, failed_key):
    client = FakeS3Client()
    backend = storage.S3Storage(client, BUCKET)
    monkeypatch.setattr(storage, "_storage", backend)
    put = client.put_object

    def fail_after_write(**kwargs):
        put(**kwargs)
        if kwargs["Key"].endswith(failed_key):
            raise OSError("upload response lost")

    monkeypatch.setattr(client, "put_object", fail_after_write)
    upload = UploadFile(io.BytesIO(make_png()), filename="photo.png")
    if failed_key == ".png":
        with pytest.raises(OSError, match="upload response lost"):
            files.save_upload("asset", 1, upload, "photo", ACTOR)
        assert not client.objects
    else:
        result = files.save_upload("asset", 1, upload, "photo", ACTOR)
        assert result["thumbnail_path"] is None
        assert set(client.objects) == {result["stored_path"]}


def test_cleanup_failure_preserves_error_and_attempts_thumbnail(admin_client, db, tmp_path,
                                                               monkeypatch, caplog):
    asset = create_asset(admin_client)
    backend = storage.LocalStorage(tmp_path)
    monkeypatch.setattr(storage, "_storage", backend)
    delete = backend.delete

    def fail_original_delete(key):
        if key.endswith(".png"):
            raise OSError("cannot delete original")
        delete(key)

    def fail_commit():
        raise RuntimeError("metadata failed")

    monkeypatch.setattr(backend, "delete", fail_original_delete)
    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="metadata failed"):
        attachments.create_attachment(db, "asset", asset["id"],
                                      UploadFile(io.BytesIO(make_png()), filename="photo.png"),
                                      "photo", ACTOR)
    assert not list(tmp_path.rglob("*.thumb.webp"))
    assert "cannot delete original" in caplog.text
    assert db.scalar(select(Attachment)) is None


@pytest.mark.parametrize("failure", ["write", "audit", "commit"])
def test_logo_failure_preserves_existing_file_and_discards_temp(db, tmp_path, monkeypatch, failure):
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    path = branding.logo_path()
    path.parent.mkdir()
    path.write_bytes(SAFE_SVG)

    def fail(*args, **kwargs):
        if failure == "write":
            args[0].write_bytes(b"partial")
        raise RuntimeError("logo failed")

    with monkeypatch.context() as patch:
        if failure == "write":
            patch.setattr(Path, "write_text", fail)
        else:
            patch.setattr(branding if failure == "audit" else db,
                          "write_audit" if failure == "audit" else "commit", fail)
        with pytest.raises(RuntimeError, match="logo failed"):
            branding.save_logo(db, UploadFile(io.BytesIO(SAFE_SVG), filename="logo.svg"), ACTOR)
    assert path.read_bytes() == SAFE_SVG
    assert list(path.parent.iterdir()) == [path]
    assert db.scalar(select(AuditLog).where(AuditLog.entity_type == "branding")) is None
