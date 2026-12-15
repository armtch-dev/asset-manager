"""Feature B: random hex tags, public QR "found device" page, and print labels."""

import io
import re

import httpx
import pytest
import qrcode
import qrcode.image.svg
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.main import app
from app.models import Asset, AuditLog, Category, User, Webhook
from app.services import assets as assets_service
from app.services import branding
from app.services import webhooks as webhooks_module
from app.services.auth import hash_password
from app.web import assets as assets_web
from tests.helpers import create_asset

TAG_RE = re.compile(r"^AT-[0-9A-F]{8}$")


# --- Feature A: tag generation -------------------------------------------------------


def test_auto_tag_matches_random_hex_format(admin_client):
    tag = create_asset(admin_client)["asset_tag"]
    assert TAG_RE.match(tag), tag


def test_prefix_override_from_settings(admin_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "asset_tag_prefix", "acme")
    tag = create_asset(admin_client)["asset_tag"]
    assert re.match(r"^ACME-[0-9A-F]{8}$", tag), tag


def test_invalid_prefix_falls_back_to_at(admin_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "asset_tag_prefix", "not valid!")
    tag = create_asset(admin_client)["asset_tag"]
    assert TAG_RE.match(tag), tag


def test_collision_retry(db, monkeypatch):
    cat_id = db.scalar(select(Category.id))
    db.add(Asset(asset_tag="AT-AAAAAAAA", name="Existing", category_id=cat_id))
    db.commit()
    # token_hex collides with the existing tag once, then yields a fresh value.
    values = iter(["aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(assets_service.secrets, "token_hex", lambda n: next(values))
    assert assets_service.next_asset_tag(db) == "AT-BBBBBBBB"


# --- Public page fixtures ------------------------------------------------------------


@pytest.fixture()
def wh_capture(db, engine, monkeypatch):
    """Route webhook emission through the test engine with an inline executor."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    class InlineExecutor:
        def submit(self, fn, *args, **kwargs):
            fn(*args, **kwargs)

    calls: list[dict] = []

    def fake_post(url, *, content=None, headers=None, timeout=None):
        calls.append({"url": url, "content": content, "headers": headers})
        return httpx.Response(200)

    monkeypatch.setattr(webhooks_module, "get_session_factory", lambda: factory)
    monkeypatch.setattr(webhooks_module, "_executor", InlineExecutor())
    monkeypatch.setattr(webhooks_module, "BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(httpx, "post", fake_post)
    return calls


def _company_id(admin_client, name: str) -> int:
    response = admin_client.post("/api/v1/companies", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def web_viewer_client(db) -> TestClient:
    db.add(User(email="qr-viewer@test.local", password_hash=hash_password("viewer-pw"),
                role="viewer"))
    db.commit()
    viewer = TestClient(app)
    response = viewer.post("/login", data={"email": "qr-viewer@test.local",
                                           "password": "viewer-pw"},
                           follow_redirects=False)
    assert response.status_code == 303, response.text
    return viewer


# --- Public page: rendering + owner resolution ---------------------------------------


def test_public_page_shows_company_name(admin_client, client):
    company = _company_id(admin_client, "Globex Corp")
    tag = create_asset(admin_client, company_id=company)["asset_tag"]
    page = client.get(f"/t/{tag}")
    assert page.status_code == 200
    assert "This device is owned by Globex Corp." in page.text
    assert tag in page.text
    assert "Report as stolen or found" in page.text


def test_public_page_falls_back_to_org_name(admin_client, client, monkeypatch):
    monkeypatch.setattr(get_settings(), "org_name", "Initech")
    tag = create_asset(admin_client)["asset_tag"]
    page = client.get(f"/t/{tag}")
    assert page.status_code == 200
    assert "owned by Initech." in page.text


def test_public_page_omits_unknown_owner(admin_client, client, monkeypatch):
    monkeypatch.setattr(get_settings(), "org_name", "")
    tag = create_asset(admin_client)["asset_tag"]
    page = client.get(f"/t/{tag}")
    assert page.status_code == 200
    assert "owned by" not in page.text
    assert "Report as stolen or found" in page.text
    assert "Staff sign in" in page.text
    for field in ("name", "email", "phone"):
        assert f'<label for="reporter-{field}"' in page.text
        assert f'<input id="reporter-{field}"' in page.text


def test_public_page_unknown_tag_404(client):
    assert client.get("/t/AT-DEADBEEF").status_code == 404


def test_public_page_needs_no_auth(admin_client):
    """The public page must render for a completely anonymous visitor."""
    tag = create_asset(admin_client)["asset_tag"]
    anon = TestClient(app)  # fresh client, no session cookie
    assert "session" not in anon.cookies
    assert anon.get(f"/t/{tag}").status_code == 200

    # A stored report does not imply a webhook was configured or delivered.
    response = anon.post(f"/t/{tag}/report", data={"reporter_email": "finder@example.com"})
    assert response.status_code == 200
    assert "Report received." in response.text
    assert "notified" not in response.text
    rescan = anon.get(f"/t/{tag}")
    assert "already been reported" in rescan.text
    assert "finder@example.com" not in rescan.text
    assert f'/t/{tag}/report' not in rescan.text


# --- Public report POST --------------------------------------------------------------


def test_report_sets_flag_audit_and_webhook(admin_client, client, db, wh_capture):
    tag = create_asset(admin_client)["asset_tag"]
    db.add(Webhook(name="qr", url="https://n8n.example.com/hook", enabled=True,
                   events=["asset.report_stolen"]))
    db.commit()

    response = client.post(f"/t/{tag}/report")
    assert response.status_code == 200
    assert "Report received" in response.text

    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    db.refresh(asset)
    assert "stolen_report" in asset.custom_fields
    assert asset.custom_fields["stolen_report"]["reported_at"]

    audit = db.scalars(
        select(AuditLog).where(AuditLog.entity_type == "asset", AuditLog.action == "update")
    ).all()
    report_audits = [a for a in audit if a.actor == "public:qr-report"]
    assert len(report_audits) == 1
    assert "stolen_report" in report_audits[0].diff["after"]

    assert [c["url"] for c in wh_capture] == ["https://n8n.example.com/hook"]


def test_report_is_idempotent(admin_client, client, db, wh_capture):
    tag = create_asset(admin_client)["asset_tag"]
    db.add(Webhook(name="qr", url="https://n8n.example.com/hook", enabled=True,
                   events=["asset.report_stolen"]))
    db.commit()

    assert client.post(f"/t/{tag}/report").status_code == 200
    second = client.post(f"/t/{tag}/report")
    assert second.status_code == 200
    assert "already been reported" in second.text

    report_audits = db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.actor == "public:qr-report")
    )
    assert report_audits == 1  # no second audit
    assert len(wh_capture) == 1  # no second webhook


def test_report_with_contact_info_stores_sanitized_values(admin_client, client, db):
    tag = create_asset(admin_client)["asset_tag"]

    response = client.post(
        f"/t/{tag}/report",
        data={
            "reporter_name": "  Jane Doe  ",
            "reporter_email": "  jane@example.com  ",
            "reporter_phone": "  555-1234  ",
        },
    )
    assert response.status_code == 200

    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    db.refresh(asset)
    report = asset.custom_fields["stolen_report"]
    assert report["reporter_name"] == "Jane Doe"
    assert report["reporter_email"] == "jane@example.com"
    assert report["reporter_phone"] == "555-1234"


def test_report_contact_values_are_truncated(admin_client, client, db):
    tag = create_asset(admin_client)["asset_tag"]

    response = client.post(
        f"/t/{tag}/report",
        data={
            "reporter_name": "N" * 300,
            "reporter_email": "e" * 300,
            "reporter_phone": "p" * 300,
        },
    )
    assert response.status_code == 200

    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    db.refresh(asset)
    report = asset.custom_fields["stolen_report"]
    assert len(report["reporter_name"]) == 200
    assert len(report["reporter_email"]) == 200
    assert len(report["reporter_phone"]) == 50


def test_report_empty_contact_fields_are_omitted(admin_client, client, db):
    tag = create_asset(admin_client)["asset_tag"]

    response = client.post(
        f"/t/{tag}/report",
        data={"reporter_name": "   ", "reporter_email": "", "reporter_phone": ""},
    )
    assert response.status_code == 200

    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    db.refresh(asset)
    report = asset.custom_fields["stolen_report"]
    assert "reporter_name" not in report
    assert "reporter_email" not in report
    assert "reporter_phone" not in report
    assert set(report.keys()) == {"reported_at"}


def test_report_idempotent_does_not_overwrite_contact_info(admin_client, client, db):
    tag = create_asset(admin_client)["asset_tag"]

    first = client.post(f"/t/{tag}/report", data={"reporter_name": "First Finder"})
    assert first.status_code == 200

    second = client.post(f"/t/{tag}/report", data={"reporter_name": "Second Finder"})
    assert second.status_code == 200
    assert "already been reported" in second.text

    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    db.refresh(asset)
    assert asset.custom_fields["stolen_report"]["reporter_name"] == "First Finder"


def test_public_page_never_reflects_submitted_contact_info(admin_client, client, db):
    tag = create_asset(admin_client)["asset_tag"]

    response = client.post(
        f"/t/{tag}/report",
        data={
            "reporter_name": "Jane Doe",
            "reporter_email": "jane@example.com",
            "reporter_phone": "555-1234",
        },
    )
    assert response.status_code == 200
    for value in ("Jane Doe", "jane@example.com", "555-1234"):
        assert value not in response.text

    # Also true on the idempotent "already reported" path.
    second = client.post(f"/t/{tag}/report", data={"reporter_name": "Someone Else"})
    for value in ("Jane Doe", "jane@example.com", "555-1234", "Someone Else"):
        assert value not in second.text


# --- Asset detail banner + dismiss ---------------------------------------------------


def _flag_stolen(db, tag: str, **contact) -> Asset:
    asset = db.scalar(select(Asset).where(Asset.asset_tag == tag))
    report = {"reported_at": "2026-07-16T10:00:00+00:00", **contact}
    asset.custom_fields = {**(asset.custom_fields or {}), "stolen_report": report}
    db.commit()
    return asset


def test_detail_banner_and_admin_dismiss(admin_client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _flag_stolen(db, tag)

    detail = admin_client.get(f"/assets/{asset_id}")
    assert detail.status_code == 200
    assert "Reported stolen/found via QR on 2026-07-16" in detail.text
    assert "Dismiss" in detail.text

    dismissed = admin_client.post(f"/assets/{asset_id}/dismiss-report")
    assert dismissed.status_code == 200
    assert dismissed.headers["HX-Redirect"] == f"/assets/{asset_id}"

    asset = db.scalar(select(Asset).where(Asset.id == asset_id))
    db.refresh(asset)
    assert "stolen_report" not in (asset.custom_fields or {})
    assert db.scalar(
        select(func.count()).select_from(AuditLog).where(
            AuditLog.entity_id == asset_id, AuditLog.action == "update"
        )
    ) >= 1


def test_detail_banner_shows_contact_info(admin_client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _flag_stolen(db, tag, reporter_name="Jane Doe", reporter_email="jane@example.com",
                 reporter_phone="555-1234")

    detail = admin_client.get(f"/assets/{asset_id}")
    assert detail.status_code == 200
    assert "Reported by Jane Doe · jane@example.com · 555-1234" in detail.text


def test_detail_banner_omits_missing_contact_parts(admin_client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _flag_stolen(db, tag, reporter_email="jane@example.com")

    detail = admin_client.get(f"/assets/{asset_id}")
    assert detail.status_code == 200
    assert "Reported by jane@example.com" in detail.text
    assert "Reported by ·" not in detail.text


def test_viewer_sees_banner_without_dismiss(admin_client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _flag_stolen(db, tag)

    viewer = web_viewer_client(db)
    detail = viewer.get(f"/assets/{asset_id}")
    assert detail.status_code == 200
    assert "Reported stolen/found via QR" in detail.text
    assert "dismiss-report" not in detail.text  # no admin dismiss control


# --- Label page ----------------------------------------------------------------------


def test_label_requires_admin_anonymous_redirects(admin_client):
    asset_id = create_asset(admin_client)["id"]
    anon = TestClient(app)  # fresh client, no session cookie
    response = anon.get(f"/assets/{asset_id}/label", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_label_forbidden_for_viewer(admin_client, db):
    asset_id = create_asset(admin_client)["id"]
    viewer = web_viewer_client(db)
    assert viewer.get(f"/assets/{asset_id}/label").status_code == 403


def test_label_renders_svg_and_encoded_url(admin_client):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    page = admin_client.get(f"/assets/{asset_id}/label")
    assert page.status_code == 200
    assert "<svg" in page.text
    assert f"/t/{tag}" in page.text
    assert tag in page.text


# --- Label styling: centre logo, dot styles, inverted colors -------------------------


@pytest.fixture()
def label_data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    return tmp_path


def _write_logo(data_dir) -> None:
    path = data_dir / "branding" / branding.LOGO_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>')


def test_label_omits_center_logo_when_none_uploaded(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    page = admin_client.get(f"/assets/{asset_id}/label?size=large")
    assert page.status_code == 200
    assert "/assets/label-logo.svg" not in page.text
    assert "Admin &rarr; Branding" in page.text
    # The 40×20 card has no room for a logo, so it never nags about one.
    assert "Admin &rarr; Branding" not in admin_client.get(f"/assets/{asset_id}/label").text


def test_label_renders_center_logo_when_uploaded(admin_client, label_data_dir):
    _write_logo(label_data_dir)
    asset_id = create_asset(admin_client)["id"]
    page = admin_client.get(f"/assets/{asset_id}/label?size=large")
    assert page.status_code == 200
    assert 'class="qr-logo" src="/assets/label-logo.svg"' in page.text
    # Only the large card carries the logo; the 18mm code needs every module.
    assert 'class="qr-logo"' not in admin_client.get(f"/assets/{asset_id}/label").text


def test_label_error_correction_stays_high_without_a_logo(admin_client, label_data_dir):
    """The logo may be added later; the coverage budget is reserved either way."""
    high = assets_web._qr_svg("https://example.test/t/AT-DEADBEEF")
    low = _svg_with_error_correction(
        "https://example.test/t/AT-DEADBEEF", qrcode.constants.ERROR_CORRECT_L
    )
    # ECC H needs more modules than ECC L for the same payload -> a bigger viewBox.
    assert _view_box(high) > _view_box(low)


def _svg_with_error_correction(data: str, level: int) -> str:
    qr = qrcode.QRCode(error_correction=level, box_size=20, border=3)
    qr.add_data(data)
    buffer = io.BytesIO()
    qr.make_image(image_factory=qrcode.image.svg.SvgPathImage).save(buffer)
    return buffer.getvalue().decode()


def _view_box(svg: str) -> float:
    return float(re.search(r'viewBox="0 0 ([\d.]+)', svg).group(1))


def test_label_dot_style_changes_the_rendered_svg(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    square = admin_client.get(f"/assets/{asset_id}/label").text
    gapped = admin_client.get(f"/assets/{asset_id}/label?dots=gapped").text
    circle = admin_client.get(f"/assets/{asset_id}/label?dots=circle").text

    assert square != gapped != circle
    # Squares snap to whole module coordinates; gapped squares inset each side by
    # 0.2 (finder-pattern "eyes" keep the solid drawer in every style).
    assert "M6,6H8V8H6z" in square
    assert not re.search(r"M\d+\.2,\d+\.2H\d+\.8V\d+\.8H\d+\.2z", square)
    assert re.search(r"M\d+\.2,\d+\.2H\d+\.8V\d+\.8H\d+\.2z", gapped)
    assert "A1,1 0 0 0" in circle  # arc commands only the circle drawer emits


def test_label_unknown_dot_style_falls_back_to_square(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    bogus = admin_client.get(f"/assets/{asset_id}/label?dots=hearts").text
    assert bogus == admin_client.get(f"/assets/{asset_id}/label?dots=square").text


def test_label_invert_flips_card_and_module_colors(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    normal = admin_client.get(f"/assets/{asset_id}/label")
    inverted = admin_client.get(f"/assets/{asset_id}/label?invert=1")

    assert 'fill="#000000"' in normal.text
    assert "border-zinc-200 inverted" not in normal.text
    assert 'fill="#ffffff"' in inverted.text
    assert 'fill="#000000"' not in inverted.text
    assert 'class="label rounded-md border border-zinc-200 inverted"' in inverted.text
    assert "some scanner apps refuse them" in inverted.text  # the caution note


def test_label_style_controls_link_to_the_same_page(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    page = admin_client.get(f"/assets/{asset_id}/label?dots=circle").text
    # Controls are plain links, so the printed label matches the screen exactly.
    assert f'href="/assets/{asset_id}/label?dots=square"' in page
    assert f'href="/assets/{asset_id}/label?dots=circle&amp;invert=1"' in page


def test_label_large_size_and_picker(admin_client, label_data_dir):
    asset_id = create_asset(admin_client)["id"]
    large = admin_client.get(f"/assets/{asset_id}/label?size=large").text
    assert 'class="label rounded-md border border-zinc-200 large"' in large
    # Size picker states the full W×H so the print dialog can be matched.
    assert "Standard · 40×20mm" in large and "Large · 50×30mm" in large
    # Style links carry the size along so the picker never loses the choice.
    assert f'href="/assets/{asset_id}/label?dots=square&amp;size=large"' in large
    # Unknown sizes fall back to the standard card.
    bogus = admin_client.get(f"/assets/{asset_id}/label?size=poster").text
    assert bogus == admin_client.get(f"/assets/{asset_id}/label").text
