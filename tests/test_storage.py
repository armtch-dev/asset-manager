"""Storage-layer tests: local filesystem default plus S3 mode via a fake client.

No boto3 client is ever constructed here — S3Storage takes its client as a
constructor argument, so these run without credentials or network.
"""

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import storage as storage_module
from app.config import (
    Settings,
    get_settings,
    normalize_s3_endpoint,
    validate_storage_settings,
)
from app.main import app
from app.models import Attachment
from app.storage import (
    LocalStorage,
    S3Storage,
    build_storage,
    content_disposition,
    get_storage,
    get_storage_health,
    set_storage,
)
from tests.helpers import create_asset
from tests.test_attachments import MINIMAL_PDF, make_png, upload

BUCKET = "test-bucket"
PREFIX = "assets/"


class FakeClientError(Exception):
    """Shaped like botocore's ClientError for the bits app.storage inspects."""

    def __init__(self, code: str, status: int = 404) -> None:
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3Client:
    """In-memory stand-in implementing the four operations S3Storage calls."""

    def __init__(self) -> None:
        self.objects: dict[str, dict] = {}
        self.calls: list[str] = []

    def put_object(self, Bucket, Key, Body, **extra):  # noqa: N803 - boto3 kwarg names
        self.calls.append("put_object")
        assert Bucket == BUCKET
        data = Body.read() if hasattr(Body, "read") else Body
        self.objects[Key] = {"body": data, "content_type": extra.get("ContentType")}
        return {}

    def head_bucket(self, Bucket):  # noqa: N803
        self.calls.append("head_bucket")
        return {}

    def head_object(self, Bucket, Key):  # noqa: N803
        self.calls.append("head_object")
        if Key not in self.objects:
            raise FakeClientError("404")
        return {"ContentLength": len(self.objects[Key]["body"])}

    def get_object(self, Bucket, Key):  # noqa: N803
        self.calls.append("get_object")
        if Key not in self.objects:
            raise FakeClientError("NoSuchKey")
        stored = self.objects[Key]
        return {"Body": io.BytesIO(stored["body"]), "ContentLength": len(stored["body"])}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.calls.append("delete_object")
        self.objects.pop(Key, None)
        return {}


@pytest.fixture()
def fake_client() -> FakeS3Client:
    return FakeS3Client()


@pytest.fixture()
def s3_storage(fake_client):
    """Swap the process-wide backend for an S3 one, then restore local mode."""
    storage = S3Storage(fake_client, BUCKET, PREFIX)
    set_storage(storage)
    yield storage
    set_storage(None)


# --- configuration ---------------------------------------------------------


def test_default_settings_are_local_mode():
    settings = get_settings()
    assert settings.storage_backend == "local"
    assert isinstance(get_storage(), LocalStorage)
    assert get_storage().root == settings.files_dir


def test_storage_backend_is_s3_when_trio_is_set():
    settings = Settings(
        s3_bucket="b", s3_access_key_id="k", s3_secret_access_key="s",
        s3_endpoint_url="https://s3.us-west-004.backblazeb2.com",
    )
    validate_storage_settings(settings)  # complete config: no error
    assert settings.storage_backend == "s3"


@pytest.mark.parametrize(
    "partial",
    [
        {"s3_bucket": "b"},
        {"s3_access_key_id": "k"},
        {"s3_bucket": "b", "s3_access_key_id": "k"},
        {"s3_bucket": "b", "s3_secret_access_key": "s"},
        {"s3_access_key_id": "k", "s3_secret_access_key": "s"},
    ],
)
def test_partial_s3_config_fails_fast(partial):
    with pytest.raises(RuntimeError, match="Incomplete S3 storage configuration"):
        validate_storage_settings(Settings(**partial))


def test_no_s3_vars_is_not_a_misconfiguration():
    validate_storage_settings(Settings())


def test_get_settings_validates_storage(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "half-configured")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="S3_ACCESS_KEY_ID"):
            get_settings()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert get_settings().storage_backend == "local"


# --- endpoint normalisation ------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        # No provider serves the S3 API without TLS, so a bare host means https.
        ("s3.us-west-002.backblazeb2.com", "https://s3.us-west-002.backblazeb2.com"),
        ("  s3.us-west-002.backblazeb2.com  ", "https://s3.us-west-002.backblazeb2.com"),
        ("minio.lan:9000", "https://minio.lan:9000"),
        # An explicit scheme is preserved verbatim — https is never downgraded
        # and http (MinIO on a LAN) is never upgraded behind the operator's back.
        ("https://s3.us-west-004.backblazeb2.com", "https://s3.us-west-004.backblazeb2.com"),
        ("http://minio.lan:9000", "http://minio.lan:9000"),
    ],
)
def test_normalize_s3_endpoint(raw, expected):
    assert normalize_s3_endpoint(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://s3.example.com",
        "s3://my-bucket",
        "://s3.example.com",
        "https://",
        "not a url",
        "https://not a host/",
    ],
)
def test_malformed_s3_endpoint_fails_fast(raw):
    with pytest.raises(RuntimeError, match="S3_ENDPOINT_URL"):
        normalize_s3_endpoint(raw)


def test_validate_storage_settings_normalizes_endpoint_in_place():
    settings = Settings(
        s3_bucket="b", s3_access_key_id="k", s3_secret_access_key="s",
        s3_endpoint_url="s3.us-west-002.backblazeb2.com",
    )
    validate_storage_settings(settings)
    assert settings.s3_endpoint_url == "https://s3.us-west-002.backblazeb2.com"


def test_get_settings_rejects_malformed_endpoint(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT_URL", "ftp://s3.example.com")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="S3_ENDPOINT_URL"):
            get_settings()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert get_settings().s3_endpoint_url == ""


def test_build_storage_picks_backend_without_touching_boto3(fake_client):
    settings = Settings(s3_bucket="b", s3_access_key_id="k", s3_secret_access_key="s")
    storage = build_storage(settings, client=fake_client)
    assert isinstance(storage, S3Storage)
    assert isinstance(build_storage(Settings()), LocalStorage)


# --- backend behaviour (same contract, both implementations) ---------------


@pytest.fixture(params=["local", "s3"])
def backend(request, tmp_path, fake_client):
    if request.param == "local":
        return LocalStorage(tmp_path)
    return S3Storage(fake_client, BUCKET, PREFIX)


def test_stage_writes_and_reads_back(backend):
    with backend.stage("asset/1/file.pdf", content_type="application/pdf") as staged:
        staged.write(b"hello ")
        staged.write(b"world")
    assert backend.exists("asset/1/file.pdf")
    assert b"".join(backend.open("asset/1/file.pdf")) == b"hello world"


def test_stage_discards_partial_write_on_error(backend):
    with pytest.raises(ValueError):
        with backend.stage("asset/1/file.pdf") as staged:
            staged.write(b"partial")
            raise ValueError("boom")
    assert not backend.exists("asset/1/file.pdf")


def test_open_missing_key_raises(backend):
    with pytest.raises(FileNotFoundError):
        list(backend.open("asset/1/nope.pdf"))


def test_delete_tolerates_missing_key(backend):
    backend.delete("asset/1/never-existed.pdf")  # no error
    with backend.stage("asset/1/file.pdf") as staged:
        staged.write(b"data")
    backend.delete("asset/1/file.pdf")
    backend.delete("asset/1/file.pdf")
    assert not backend.exists("asset/1/file.pdf")


def test_s3_keys_carry_the_prefix_but_stored_keys_do_not(fake_client):
    storage = S3Storage(fake_client, BUCKET, PREFIX)
    with storage.stage("asset/7/photo.png", content_type="image/png") as staged:
        staged.write(b"png-bytes")
    assert list(fake_client.objects) == ["assets/asset/7/photo.png"]
    assert fake_client.objects["assets/asset/7/photo.png"]["content_type"] == "image/png"
    assert storage.exists("asset/7/photo.png")


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [("", "asset/1/x"), ("media", "media/asset/1/x"), ("/media/", "media/asset/1/x")],
)
def test_prefix_normalisation(fake_client, prefix, expected):
    assert S3Storage(fake_client, BUCKET, prefix).object_key("asset/1/x") == expected


def test_content_disposition_header_matches_starlette():
    assert content_disposition("inline", None) is None
    assert content_disposition("inline", "a.pdf") == 'inline; filename="a.pdf"'
    assert content_disposition("inline", "räksmörgås.pdf").startswith(
        "inline; filename*=utf-8''"
    )


# --- backend health status -------------------------------------------------
#
# `_start_health_refresh` is monkeypatched to `_refresh_health` so the probe
# runs inline instead of racing a background thread (same seam test_updates.py
# uses for the update check). The `s3_storage` fixture resets the health cache
# on both setup and teardown via `set_storage()`.


@pytest.fixture()
def inline_health_probe(monkeypatch):
    monkeypatch.setattr(storage_module, "_start_health_refresh", storage_module._refresh_health)


def test_local_backend_is_always_healthy():
    set_storage(None)
    assert get_storage_health() == {
        "backend": "local", "healthy": True, "error": None, "checked_at": None,
    }


def test_s3_health_probe_head_buckets_once_and_reports_healthy(s3_storage, inline_health_probe):
    first = get_storage_health()
    assert first["backend"] == "s3"  # cold cache answers immediately, probe runs after
    assert s3_storage.client.calls.count("head_bucket") == 1

    second = get_storage_health()
    assert second["healthy"] is True
    assert second["error"] is None
    assert second["checked_at"] > 0
    assert s3_storage.client.calls.count("head_bucket") == 1  # cache still fresh


def test_s3_health_probe_reports_unreachable(s3_storage, inline_health_probe, monkeypatch):
    def boom(Bucket):  # noqa: N803
        raise FakeClientError("AccessDenied", status=403)

    monkeypatch.setattr(s3_storage.client, "head_bucket", boom)
    get_storage_health()
    status = get_storage_health()
    assert status == {
        "backend": "s3", "healthy": False, "error": "AccessDenied",
        "checked_at": status["checked_at"],
    }
    assert status["checked_at"] > 0


def test_no_stacked_health_refresh_when_one_in_flight(s3_storage, monkeypatch):
    storage_module._health["refreshing"] = True
    started = []
    monkeypatch.setattr(storage_module, "_start_health_refresh", lambda: started.append(1))
    get_storage_health()
    assert started == []


def test_failed_upload_marks_storage_unhealthy_immediately(s3_storage):
    def boom(**kwargs):
        raise FakeClientError("SignatureDoesNotMatch", status=403)

    s3_storage.client.put_object = boom
    with pytest.raises(FakeClientError):
        with s3_storage.stage("asset/1/file.pdf") as staged:
            staged.write(b"data")

    status = get_storage_health()
    assert status["healthy"] is False
    assert "SignatureDoesNotMatch" in status["error"]


def test_failed_download_marks_storage_unhealthy_immediately(s3_storage):
    def boom(**kwargs):
        raise FakeClientError("EndpointConnectionError", status=500)

    s3_storage.client.get_object = boom
    with pytest.raises(FakeClientError):
        list(s3_storage.open("asset/1/file.pdf"))
    assert get_storage_health()["healthy"] is False


def test_successful_operation_clears_an_unhealthy_verdict(s3_storage):
    storage_module.mark_storage_unhealthy(RuntimeError("earlier outage"))
    with s3_storage.stage("asset/1/file.pdf") as staged:
        staged.write(b"data")
    assert get_storage_health()["healthy"] is True


def test_missing_object_is_not_an_outage(s3_storage):
    """A 404 says the key is gone, not that the bucket is unreachable."""
    storage_module.mark_storage_unhealthy(RuntimeError("earlier outage"))
    assert s3_storage.exists("asset/1/never-existed.pdf") is False
    assert get_storage_health()["healthy"] is False  # unchanged either way


# --- end-to-end through the API in S3 mode ---------------------------------


def test_s3_upload_stores_object_and_thumbnail_under_prefix(admin_client, db, s3_storage):
    asset = create_asset(admin_client)
    png = make_png()
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", png, "image/png", doc_type="photo",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    attachment = db.get(Attachment, body["id"])

    # DB keys stay prefix-free and backend-independent.
    assert attachment.stored_path.startswith(f"asset/{asset['id']}/")
    assert attachment.thumbnail_path.endswith(".thumb.webp")
    objects = s3_storage.client.objects
    assert sorted(objects) == sorted(
        [PREFIX + attachment.stored_path, PREFIX + attachment.thumbnail_path]
    )
    assert objects[PREFIX + attachment.stored_path]["body"] == png
    assert objects[PREFIX + attachment.stored_path]["content_type"] == "image/png"
    assert objects[PREFIX + attachment.thumbnail_path]["content_type"] == "image/webp"

    # Nothing was written to the local files directory.
    assert not (get_settings().files_dir / attachment.stored_path).exists()


def test_s3_download_and_thumbnail_stream(admin_client, s3_storage):
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "invoice.pdf", MINIMAL_PDF, "application/pdf", doc_type="invoice",
    )
    attachment_id = created.json()["id"]

    download = admin_client.get(f"/api/v1/attachments/{attachment_id}/download")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/pdf"
    assert download.headers["content-disposition"] == 'inline; filename="invoice.pdf"'
    assert download.content == MINIMAL_PDF

    png_upload = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png", doc_type="photo",
    )
    thumb = admin_client.get(f"/api/v1/attachments/{png_upload.json()['id']}/thumbnail")
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(thumb.content)) as image:
        assert image.format == "WEBP"
        assert image.width == 400


def test_s3_preview_endpoint_streams_inline(admin_client, s3_storage):
    """The dedicated preview route streams the same bytes as /download,
    inline, through the S3 (proxied StreamingResponse) code path too."""
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "invoice.pdf", MINIMAL_PDF, "application/pdf", doc_type="invoice",
    )
    attachment_id = created.json()["id"]

    preview = admin_client.get(f"/api/v1/attachments/{attachment_id}/preview")
    assert preview.status_code == 200
    assert preview.headers["content-type"] == "application/pdf"
    assert preview.headers["content-disposition"] == 'inline; filename="invoice.pdf"'
    assert preview.content == MINIMAL_PDF

    # /download's own disposition is untouched by /preview existing.
    download = admin_client.get(f"/api/v1/attachments/{attachment_id}/download")
    assert download.headers["content-disposition"] == 'inline; filename="invoice.pdf"'


def test_s3_download_requires_auth(admin_client, s3_storage):
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "invoice.pdf", MINIMAL_PDF, "application/pdf", doc_type="invoice",
    )
    anon = TestClient(app)
    assert anon.get(f"/api/v1/attachments/{created.json()['id']}/download").status_code == 401


def test_s3_download_of_vanished_object_is_404(admin_client, s3_storage):
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "invoice.pdf", MINIMAL_PDF, "application/pdf", doc_type="invoice",
    )
    s3_storage.client.objects.clear()
    response = admin_client.get(f"/api/v1/attachments/{created.json()['id']}/download")
    assert response.status_code == 404


def test_s3_delete_removes_objects_and_tolerates_missing(admin_client, s3_storage):
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png", doc_type="photo",
    )
    attachment_id = created.json()["id"]
    assert len(s3_storage.client.objects) == 2
    assert admin_client.delete(f"/api/v1/attachments/{attachment_id}").status_code == 204
    assert s3_storage.client.objects == {}

    # Deleting an attachment whose objects are already gone still succeeds.
    second = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo2.png", make_png(), "image/png", doc_type="photo",
    )
    s3_storage.client.objects.clear()
    assert admin_client.delete(f"/api/v1/attachments/{second.json()['id']}").status_code == 204


def test_s3_oversized_upload_leaves_no_objects(admin_client, s3_storage, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_upload_mb", 1)
    asset = create_asset(admin_client)
    oversized = make_png() + b"\0" * (2 * 1024 * 1024)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "big.png", oversized, "image/png",
    )
    assert response.status_code == 413
    assert s3_storage.client.objects == {}


def test_s3_rejected_content_type_never_hits_the_bucket(admin_client, s3_storage):
    asset = create_asset(admin_client)
    response = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "notes.png", b"this is just plain text, not an image", "image/png",
    )
    assert response.status_code == 415
    assert s3_storage.client.objects == {}


def test_local_mode_still_writes_to_disk(admin_client, db):
    """The default backend is untouched when no S3 vars are configured."""
    asset = create_asset(admin_client)
    created = upload(
        admin_client, f"/api/v1/assets/{asset['id']}/attachments",
        "photo.png", make_png(), "image/png", doc_type="photo",
    )
    attachment = db.get(Attachment, created.json()["id"])
    files_dir = get_settings().files_dir
    assert (files_dir / attachment.stored_path).is_file()
    assert (files_dir / attachment.thumbnail_path).is_file()
