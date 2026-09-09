"""Warranty & release-date lookup tests (httpx.MockTransport; no live calls)."""

import json
from datetime import date

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.integrations import WARRANTY_LOOKUPS
from app.integrations.apple_serial import decode_apple_serial
from app.integrations.warranty_base import detect_brand, looks_like_serial
from app.models import Asset, ComputerDetail, Webhook
from app.services import warranty as warranty_service
from app.services import webhooks as webhooks_module
from tests.helpers import category_id, create_asset

APPLE_COVERAGE_PAYLOAD = {
    "serialNumber": "C02XL0GHJGH5",
    "warrantyStatus": "Apple Limited Warranty",
    "coverageStartDate": "01/15/2026",
    "coverageEndDate": "01/14/2029",
    "purchaseDate": "01/15/2026",
    "configDescription": 'MacBook Pro 14"',
    "productName": "MacBook Pro",
}


class InlineExecutor:
    """Runs submitted deliveries synchronously in the caller's thread."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


@pytest.fixture()
def wh_env(db, engine, monkeypatch):
    """Webhook sessions on the test engine; inline executor; no backoff sleeps."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(webhooks_module, "get_session_factory", lambda: factory)
    monkeypatch.setattr(webhooks_module, "_executor", InlineExecutor())
    monkeypatch.setattr(webhooks_module, "BACKOFF_SECONDS", (0.0, 0.0))
    return factory


@pytest.fixture
def ai_configured(monkeypatch):
    from app.config import get_settings
    from app.services import ai as ai_service

    settings = get_settings()
    monkeypatch.setattr(settings, "ai_enabled", True)
    monkeypatch.setattr(settings, "ai_base_url", "https://mock-ai.example/v1")
    monkeypatch.setattr(settings, "ai_model", "mock/model")
    monkeypatch.setattr(ai_service, "RETRY_BACKOFF_SECONDS", 0.0)
    return settings


APPLE_MODEL_XML = (
    '<?xml version="1.0" encoding="utf-8"?><root><name>CPU Name</name>'
    "<configCode>MacBook Pro (16-inch, 2021)</configCode>"
    "<locale>en_US</locale></root>"
)


def _apple_mock_client(monkeypatch, payload=None, status=200, model_xml=APPLE_MODEL_XML):
    def handler(request: httpx.Request) -> httpx.Response:
        if "support-sp.apple.com" in str(request.url):
            return httpx.Response(200, text=model_xml)
        return httpx.Response(status, json=payload if payload is not None else {})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(WARRANTY_LOOKUPS["apple"], "client", client)
    return client


def computer_category(admin_client) -> int:
    return category_id(admin_client, "Laptop")


def make_computer(admin_client, **overrides) -> dict:
    payload = {"name": "MacBook Pro 14", "category_id": computer_category(admin_client)}
    payload.update(overrides)
    return create_asset(admin_client, **payload)


# --- Serial decode + brand detection ------------------------------------------------


def test_apple_serial_decode_known_format():
    decoded = decode_apple_serial("C02XL0GHJGH5")
    assert decoded is not None
    assert decoded["manufacture_year"] == 2012
    assert decoded["week_code"] == "XL"
    assert decoded["plant"] == "C0"


def test_apple_serial_decode_randomized_or_invalid():
    assert decode_apple_serial("FVFXV0Q3KN") is None  # 2021+ randomized 10-char
    assert decode_apple_serial("ZZZ") is None
    assert decode_apple_serial("C02XL0GHJGH")["manufacture_year"] == 2002  # 11-char era
    assert decode_apple_serial("C0QXL0GHJGH5") is None  # year char beyond the table


def test_detect_brand_by_name_and_serial():
    assert detect_brand("Apple Inc.", None) == "apple"
    assert detect_brand("Dell", None) == "dell"
    assert detect_brand("Lenovo", None) == "lenovo"
    assert detect_brand("Hewlett-Packard", None) == "hp"
    assert detect_brand(None, "C02XL0GHJGH5") == "apple"
    assert detect_brand(None, "ABC1234") == "dell"  # 7-char service tag
    assert detect_brand(None, None) is None
    assert looks_like_serial("C02XL0GHJGH5") is True
    assert looks_like_serial("x" * 40) is False


# --- Apple connector ------------------------------------------------------------------


def test_apple_connector_parses_coverage(monkeypatch):
    _apple_mock_client(monkeypatch, payload=APPLE_COVERAGE_PAYLOAD)
    result = WARRANTY_LOOKUPS["apple"].lookup("C02XL0GHJGH5", {})
    assert result.purchase_date == date(2026, 1, 15)
    assert result.warranty_expires == date(2029, 1, 14)
    assert result.coverage_status == "Apple Limited Warranty"
    assert result.release_year == 2012  # from the offline serial decode
    assert result.warnings == []


def test_apple_connector_http_error_degrades(monkeypatch):
    _apple_mock_client(monkeypatch, payload={"error": "nope"}, status=500)
    result = WARRANTY_LOOKUPS["apple"].lookup("C02XL0GHJGH5", {})
    assert result.purchase_date is None
    assert result.warranty_expires is None
    assert result.release_year == 2012
    assert any("HTTP 500" in warning for warning in result.warnings)


def test_apple_blocked_coverage_still_resolves_model(monkeypatch):
    _apple_mock_client(monkeypatch, status=403)
    result = WARRANTY_LOOKUPS["apple"].lookup("FVFHX6KFQ6L4", {})
    assert result.purchase_date is None
    assert result.warranty_expires is None
    assert result.model_hint == "MacBook Pro (16-inch, 2021)"
    assert any("CAPTCHA" in warning for warning in result.warnings)


def test_apple_model_snippet_lookup(monkeypatch):
    _apple_mock_client(monkeypatch)
    # 12-char legacy serial -> last 4 chars are the config snippet.
    result = WARRANTY_LOOKUPS["apple"].lookup("C02XL0GHJGH5", {})
    assert result.model_hint == "MacBook Pro (16-inch, 2021)"


def test_apple_unknown_snippet_and_randomized_serial_degrade(monkeypatch):
    _apple_mock_client(
        monkeypatch, model_xml="<root><error>0009</error></root>"
    )
    # 10-char randomized serial: no decode, no snippet, no dates.
    result = WARRANTY_LOOKUPS["apple"].lookup("JN2PTG6FM0", {})
    assert result.release_year is None
    assert result.model_hint is None
    assert result.warranty_expires is None


# --- Lenovo connector -------------------------------------------------------------------


LENOVO_PRODUCT_ID = "LAPTOPS-AND-NETBOOKS/THINKPAD-E14-LAPTOPS/E14-TYPE-20T7/PF2W2GLT"
LENOVO_HTML = f"""<html><body>
<script>var warrantyData = {{"ProductId":"PF2W2GLT","FullProductId":"{LENOVO_PRODUCT_ID}",
"ProductName":"ThinkPad E14 Gen 2","BaseWarranties":[
{{"Start":"2021-07-05","End":"2022-07-04","StatusV2":"Expired","Name":"1Y Depot"}}],
"UpmaWarranties":[{{"Start":"2021-07-05","End":"2024-07-04","StatusV2":"Expired",
"Name":"3Y On-site, 9X5"}}],"ContractWarranties":[]}};</script>
</body></html>"""


def _lenovo_mock_client(monkeypatch, *, resolver_status=200, resolver_payload=None,
                        page_status=200, page_html=LENOVO_HTML):
    def handler(request: httpx.Request) -> httpx.Response:
        if "mse/getproducts" in str(request.url):
            return httpx.Response(
                resolver_status,
                json=resolver_payload if resolver_payload is not None else [
                    {"Id": LENOVO_PRODUCT_ID, "Serial": "PF2W2GLT", "Type": "Product.Serial"},
                ],
            )
        return httpx.Response(page_status, text=page_html)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(WARRANTY_LOOKUPS["lenovo"], "client", client)
    return client


def test_lenovo_connector_parses_entitlements(monkeypatch):
    _lenovo_mock_client(monkeypatch)
    result = WARRANTY_LOOKUPS["lenovo"].lookup("PF2W2GLT", {})
    assert result.warranty_expires == date(2024, 7, 4)  # latest End across entitlements
    assert result.purchase_date == date(2021, 7, 5)
    assert result.coverage_status == "Expired"
    assert result.model_hint == "ThinkPad E14 Gen 2"
    assert result.warnings == []


def test_lenovo_unknown_serial_degrades(monkeypatch):
    _lenovo_mock_client(monkeypatch, resolver_payload=[])
    result = WARRANTY_LOOKUPS["lenovo"].lookup("ZZZZZZ99", {})
    assert result.warranty_expires is None
    assert any("did not recognize" in warning for warning in result.warnings)


def test_lenovo_http_error_degrades(monkeypatch):
    _lenovo_mock_client(monkeypatch, resolver_status=403)
    result = WARRANTY_LOOKUPS["lenovo"].lookup("PF2W2GLT", {})
    assert result.warranty_expires is None
    assert any("HTTP 403" in warning for warning in result.warnings)


def test_lenovo_page_without_blob_degrades(monkeypatch):
    _lenovo_mock_client(monkeypatch, page_html="<html><body>maintenance</body></html>")
    result = WARRANTY_LOOKUPS["lenovo"].lookup("PF2W2GLT", {})
    assert result.warranty_expires is None
    assert any("no entitlement data" in warning for warning in result.warnings)


# --- Service --------------------------------------------------------------------------


def test_lookup_requires_computer_category(admin_client, monkeypatch):
    monitor = create_asset(admin_client, name="Dell 4K", category_id=category_id(admin_client, "Monitor"))
    response = admin_client.post(f"/api/v1/assets/{monitor['id']}/warranty/lookup")
    assert response.status_code == 422
    assert "computer-type" in response.json()["detail"]


def test_lookup_requires_serial(admin_client, monkeypatch):
    computer = make_computer(admin_client)
    response = admin_client.post(f"/api/v1/assets/{computer['id']}/warranty/lookup")
    assert response.status_code == 422
    assert "serial" in response.json()["detail"]


def test_lookup_apple_proposal_and_apply(admin_client, db, monkeypatch, wh_env):
    _apple_mock_client(monkeypatch, payload=APPLE_COVERAGE_PAYLOAD)
    webhook = Webhook(
        name="warranty-test",
        url="https://hooks.example.invalid/warranty",
        events=["asset.warranty_updated"],
        enabled=True,
    )
    db.add(webhook)
    db.commit()

    class Recorder:
        def __call__(self, url, *, content=None, headers=None, timeout=None):
            return httpx.Response(200)

    monkeypatch.setattr(httpx, "post", Recorder())

    computer = make_computer(
        admin_client, brand="Apple", serial_number="C02XL0GHJGH5"
    )
    lookup = admin_client.post(f"/api/v1/assets/{computer['id']}/warranty/lookup")
    assert lookup.status_code == 200
    body = lookup.json()
    assert body["purchase_date"] == "2026-01-15"
    assert body["warranty_expires"] == "2029-01-14"
    assert body["release_year"] == 2012
    assert "apple_coverage" in body["sources"]

    # Lookup alone writes nothing.
    stored = db.get(Asset, computer["id"])
    assert stored.warranty_expires is None

    apply = admin_client.post(
        f"/api/v1/assets/{computer['id']}/warranty/apply",
        json={"purchase_date": "2026-01-15", "warranty_expires": "2029-01-14",
              "release_year": 2012},
    )
    assert apply.status_code == 200
    # The db fixture session cached the asset with expire_on_commit=False, so
    # expire it to observe the apply endpoint's separate-session commit.
    db.expire_all()
    stored = db.get(Asset, computer["id"])
    assert stored.purchase_date == date(2026, 1, 15)
    assert stored.warranty_expires == date(2029, 1, 14)
    assert stored.custom_fields["release_year"] == 2012

    # Audit entry + webhook delivery exist.
    from sqlalchemy import select

    from app.models import AuditLog, WebhookDelivery

    assert db.scalar(
        select(AuditLog).where(
            AuditLog.action == "warranty_update", AuditLog.entity_id == computer["id"]
        )
    ) is not None
    assert db.scalar(
        select(WebhookDelivery).where(WebhookDelivery.event == "asset.warranty_updated")
    ) is not None


def test_apply_requires_admin(admin_client, viewer_client, monkeypatch):
    _apple_mock_client(monkeypatch, payload=APPLE_COVERAGE_PAYLOAD)
    computer = make_computer(
        admin_client, brand="Apple", serial_number="C02XL0GHJGH5"
    )
    response = viewer_client.post(
        f"/api/v1/assets/{computer['id']}/warranty/apply",
        json={"warranty_expires": "2029-01-14"},
    )
    assert response.status_code == 403


def test_raw_payload_scan_avoids_network(admin_client, db, monkeypatch):
    """Warranty fields already in computer_detail.raw surface without any vendor call."""
    computer = make_computer(admin_client, brand="Microsoft", serial_number="SURFACE12345")
    detail = ComputerDetail(
        asset_id=computer["id"],
        raw={"warrantyExpirationDate": "2028-06-01", "enrolledDateTime": "2025-06-01T10:00:00Z"},
    )
    db.add(detail)
    db.commit()

    called = {"count": 0}

    class SpyLookup:
        provider = "spy"

        def lookup(self, serial, settings):
            called["count"] += 1
            from app.integrations.warranty_base import WarrantyResult

            return WarrantyResult(source="spy")

        def test_connection(self, settings):
            return True, ""

    monkeypatch.setitem(warranty_service.WARRANTY_LOOKUPS, "spy", SpyLookup())
    monkeypatch.setattr(warranty_service, "detect_brand", lambda brand, serial: "spy")

    proposal = warranty_service.lookup_asset_warranty(db, computer["id"])
    assert proposal["purchase_date"] == date(2025, 6, 1)
    assert proposal["warranty_expires"] == date(2028, 6, 1)
    assert "synced_payload" in proposal["sources"]
    assert called["count"] == 1  # provider still consulted, synced data merged


# --- Web UI ---------------------------------------------------------------------------


def test_system_tab_shows_warranty_controls(admin_client):
    computer = make_computer(admin_client, serial_number="C02XL0GHJGH5")
    tab = admin_client.get(f"/assets/{computer['id']}/tabs/system")
    assert tab.status_code == 200
    assert "Warranty &amp; release dates" in tab.text
    assert f"/assets/{computer['id']}/warranty/lookup" in tab.text


def test_web_lookup_renders_proposal(admin_client, monkeypatch):
    _apple_mock_client(monkeypatch, payload=APPLE_COVERAGE_PAYLOAD)
    computer = make_computer(
        admin_client, brand="Apple", serial_number="C02XL0GHJGH5"
    )
    response = admin_client.post(f"/assets/{computer['id']}/warranty/lookup")
    assert response.status_code == 200
    assert "Warranty proposal" in response.text
    assert "01/14/2029" not in response.text  # ISO date rendered for the form
    assert 'value="2029-01-14"' in response.text


def test_web_apply_redirects_to_detail(admin_client, monkeypatch):
    _apple_mock_client(monkeypatch, payload=APPLE_COVERAGE_PAYLOAD)
    computer = make_computer(
        admin_client, brand="Apple", serial_number="C02XL0GHJGH5"
    )
    response = admin_client.post(
        f"/assets/{computer['id']}/warranty/apply",
        data={"warranty_expires": "2029-01-14"},
    )
    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/assets/{computer['id']}"


def test_paste_modal_requires_text(admin_client):
    computer = make_computer(admin_client, serial_number="C02XL0GHJGH5")
    response = admin_client.post(
        f"/assets/{computer['id']}/warranty/paste", data={"text": ""}
    )
    assert response.status_code == 422
    assert "Paste some text" in response.text


# --- LLM extractor (B5.4) --------------------------------------------------------------


WARRANTY_JSON = {
    "choices": [
        {
            "message": {
                "content": json.dumps(
                    {
                        "purchase_date": "2026-01-15",
                        "warranty_expires": "2027-01-14",
                        "coverage_status": "Apple Limited Warranty",
                        "release_year": 2021,
                    }
                )
            }
        }
    ]
}


def test_warranty_extract_api(admin_client, monkeypatch, ai_configured):
    from app.services import ai as ai_service

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=WARRANTY_JSON)

    monkeypatch.setattr(
        ai_service,
        "_client",
        lambda: httpx.Client(
            base_url="https://mock-ai.example/v1", transport=httpx.MockTransport(handler)
        ),
    )
    response = admin_client.post(
        "/api/v1/ai/warranty-extract", json={"text": "Coverage ends January 14, 2027."}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["purchase_date"] == "2026-01-15"
    assert body["warranty_expires"] == "2027-01-14"
    assert body["release_year"] == 2021
