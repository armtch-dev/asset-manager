"""Admin-uploaded QR label logo: upload validation, storage, and serving.

The logo is instance configuration on the local filesystem (DATA_DIR/branding),
never the attachment storage seam, so these tests point ``data_dir`` at a tmp
path and assert against real files.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.main import app
from app.models import AuditLog, User
from app.services import branding
from app.services.auth import hash_password

SAFE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<circle cx="12" cy="12" r="10" fill="#123456"/></svg>'
)
# The common "vector wrapper around an embedded raster" export: allowed.
DATA_IMAGE_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<image href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==" width="24" height="24"/>'
    b"</svg>"
)
FRAGMENT_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<defs><circle id="dot" cx="12" cy="12" r="4"/></defs><use href="#dot"/></svg>'
)
EXTERNAL_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<image href="http://evil.example.com/pixel.png" width="24" height="24"/></svg>'
)
SCRIPT_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<script>fetch("https://evil.example.com")</script><circle r="4"/></svg>'
)
ONLOAD_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" onload="alert(1)">'
    b'<circle r="4"/></svg>'
)
FOREIGN_OBJECT_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<foreignObject width="24" height="24"><body xmlns="http://www.w3.org/1999/xhtml">'
    b"hi</body></foreignObject></svg>"
)
JAVASCRIPT_HREF_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<a href="javascript:alert(1)"><circle r="4"/></a></svg>'
)
NESTED_SVG_DATA_URI = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
    b'<image href="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=" width="24" height="24"/></svg>'
)
ENTITY_SVG = (
    b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    b'<svg xmlns="http://www.w3.org/2000/svg"><text>&xxe;</text></svg>'
)
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Point DATA_DIR at a per-test directory so branding writes are isolated."""
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    return tmp_path


def upload(client, content: bytes, filename: str = "logo.svg"):
    return client.post(
        "/admin/branding/logo",
        files={"file": (filename, content, "image/svg+xml")},
    )


def web_viewer(db) -> TestClient:
    db.add(User(email="brand-viewer@test.local",
                password_hash=hash_password("viewer-pw"), role="viewer"))
    db.commit()
    viewer = TestClient(app)
    response = viewer.post("/login", data={"email": "brand-viewer@test.local",
                                           "password": "viewer-pw"},
                           follow_redirects=False)
    assert response.status_code == 303, response.text
    return viewer


# --- Upload: happy paths -------------------------------------------------------------


def test_upload_stores_sanitized_logo(admin_client, data_dir, db):
    response = upload(admin_client, SAFE_SVG)
    assert response.status_code == 200, response.text
    assert "Label logo saved." in response.text

    stored = data_dir / "branding" / "qr-logo.svg"
    assert stored.is_file()
    assert stored.read_bytes() == SAFE_SVG
    assert branding.has_logo()

    entry = db.scalar(select(AuditLog).where(AuditLog.entity_type == "branding"))
    assert entry is not None
    assert entry.action == "create"
    assert entry.diff["after"]["filename"] == "logo.svg"


def test_upload_allows_embedded_data_image_href(admin_client, data_dir):
    assert upload(admin_client, DATA_IMAGE_SVG).status_code == 200
    assert branding.load_logo() == DATA_IMAGE_SVG


def test_upload_allows_local_fragment_href(admin_client, data_dir):
    assert upload(admin_client, FRAGMENT_SVG).status_code == 200


def test_upload_replaces_existing_logo(admin_client, data_dir, db):
    assert upload(admin_client, SAFE_SVG).status_code == 200
    assert upload(admin_client, DATA_IMAGE_SVG, filename="new.svg").status_code == 200
    assert branding.load_logo() == DATA_IMAGE_SVG

    actions = [entry.action for entry in db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "branding").order_by(AuditLog.id)
    )]
    assert actions == ["create", "update"]


# --- Upload: rejections --------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        (SCRIPT_SVG, "script&gt; element"),  # the detail is HTML-escaped in the banner
        (ONLOAD_SVG, "event handler"),
        (FOREIGN_OBJECT_SVG, "foreignObject&gt; element"),
        (JAVASCRIPT_HREF_SVG, "javascript: URL"),
        (ENTITY_SVG, "entity declaration"),
    ],
)
def test_upload_rejects_dangerous_svg(admin_client, data_dir, payload, fragment):
    response = upload(admin_client, payload)
    assert response.status_code == 422, response.text
    assert fragment in response.text
    assert not branding.has_logo()


def test_upload_rejects_external_href(admin_client, data_dir):
    response = upload(admin_client, EXTERNAL_SVG)
    assert response.status_code == 422, response.text
    assert "external content" in response.text
    assert not branding.has_logo()


def test_upload_rejects_nested_svg_data_uri(admin_client, data_dir):
    """data:image/… is allowed, but a nested SVG could smuggle script back in."""
    assert upload(admin_client, NESTED_SVG_DATA_URI).status_code == 422
    assert not branding.has_logo()


def test_upload_rejects_non_svg_file(admin_client, data_dir):
    response = admin_client.post(
        "/admin/branding/logo", files={"file": ("logo.png", PNG_BYTES, "image/png")}
    )
    assert response.status_code == 415, response.text
    assert "must be an .svg file" in response.text
    assert not branding.has_logo()


def test_upload_rejects_svg_named_file_that_is_not_svg(admin_client, data_dir):
    response = upload(admin_client, b"just some text, honest")
    assert response.status_code == 415
    assert "does not look like an SVG" in response.text


def test_upload_rejects_oversized_file(admin_client, data_dir):
    padding = b"x" * (branding.MAX_LOGO_BYTES + 1)
    oversized = b'<svg xmlns="http://www.w3.org/2000/svg"><!-- ' + padding + b" --></svg>"
    response = upload(admin_client, oversized)
    assert response.status_code == 413, response.text
    assert "512 KB or smaller" in response.text
    assert not branding.has_logo()


def test_upload_accepts_file_at_the_size_cap(admin_client, data_dir):
    head = b'<svg xmlns="http://www.w3.org/2000/svg"><!--'
    tail = b"--></svg>"
    at_cap = head + b"x" * (branding.MAX_LOGO_BYTES - len(head) - len(tail)) + tail
    assert len(at_cap) == branding.MAX_LOGO_BYTES
    assert upload(admin_client, at_cap).status_code == 200


def test_upload_rejects_empty_file(admin_client, data_dir):
    assert upload(admin_client, b"   ").status_code == 422


# --- Remove ---------------------------------------------------------------------------


def test_remove_deletes_logo_and_audits(admin_client, data_dir, db):
    assert upload(admin_client, SAFE_SVG).status_code == 200
    response = admin_client.post("/admin/branding/logo/delete")
    assert response.status_code == 200, response.text
    assert "Label logo removed." in response.text
    assert not branding.has_logo()
    assert not (data_dir / "branding" / "qr-logo.svg").exists()

    actions = [entry.action for entry in db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "branding").order_by(AuditLog.id)
    )]
    assert actions == ["create", "delete"]


def test_remove_without_logo_is_404(admin_client, data_dir):
    response = admin_client.post("/admin/branding/logo/delete")
    assert response.status_code == 404
    assert "no label logo to remove" in response.text


# --- Authorization --------------------------------------------------------------------


def test_viewer_cannot_upload_or_remove(client, db, data_dir):
    viewer = web_viewer(db)
    assert viewer.post("/admin/branding/logo",
                       files={"file": ("logo.svg", SAFE_SVG, "image/svg+xml")}
                       ).status_code == 403
    assert viewer.post("/admin/branding/logo/delete").status_code == 403
    assert viewer.get("/admin/tabs/branding").status_code == 403
    assert not branding.has_logo()


def test_anonymous_upload_redirects_to_login(client, data_dir):
    anon = TestClient(app)
    response = anon.post("/admin/branding/logo",
                         files={"file": ("logo.svg", SAFE_SVG, "image/svg+xml")},
                         follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_branding_tab_renders(admin_client, data_dir):
    page = admin_client.get("/admin?tab=branding")
    assert page.status_code == 200
    assert "Label logo" in page.text
    assert "No logo uploaded." in page.text

    assert upload(admin_client, SAFE_SVG).status_code == 200
    page = admin_client.get("/admin/tabs/branding")
    assert page.status_code == 200
    assert "/assets/label-logo.svg" in page.text
    assert "Remove" in page.text


# --- Serving route --------------------------------------------------------------------


def test_label_logo_route_serves_svg_with_hardening_headers(admin_client, data_dir):
    assert upload(admin_client, SAFE_SVG).status_code == 200
    response = admin_client.get("/assets/label-logo.svg")
    assert response.status_code == 200
    assert response.content == SAFE_SVG
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'"
    )
    assert response.headers["x-content-type-options"] == "nosniff"


def test_label_logo_route_404_without_logo(admin_client, data_dir):
    assert admin_client.get("/assets/label-logo.svg").status_code == 404


def test_label_logo_route_allows_viewers(admin_client, db, data_dir):
    """Viewers see asset pages, so the label logo must not be admin-gated."""
    assert upload(admin_client, SAFE_SVG).status_code == 200
    assert web_viewer(db).get("/assets/label-logo.svg").status_code == 200


def test_label_logo_route_requires_a_session(admin_client, data_dir):
    assert upload(admin_client, SAFE_SVG).status_code == 200
    anon = TestClient(app)
    response = anon.get("/assets/label-logo.svg", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
