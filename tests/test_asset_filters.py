"""Web-level tests for the assets list filter bar, pagination, and per-page control."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD
from tests.helpers import create_asset, create_person


def web_login(client, email, password):
    return client.post(
        "/login", data={"email": email, "password": password}, follow_redirects=False
    )


@pytest.fixture()
def web_admin(client):
    response = web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    return client


def _location_id(web_admin, name: str = "HQ") -> int:
    response = web_admin.post("/api/v1/locations", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_location_filter_narrows_web_table(web_admin):
    location_id = _location_id(web_admin)
    create_asset(web_admin, name="Filtered In", location_id=location_id)
    create_asset(web_admin, name="Filtered Out")

    response = web_admin.get(
        "/assets", params={"location_id": location_id}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert "Filtered In" in response.text
    assert "Filtered Out" not in response.text


def test_brand_filter_narrows_web_table(web_admin):
    create_asset(web_admin, name="Apple thing", brand="Apple")
    create_asset(web_admin, name="Dell thing", brand="Dell")

    response = web_admin.get("/assets", params={"brand": "app"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "Apple thing" in response.text
    assert "Dell thing" not in response.text


@pytest.mark.parametrize(
    "params",
    [
        {"category_id": ""},
        {"location_id": ""},
        {"company_id": ""},
    ],
)
def test_empty_string_int_filters_tolerated(web_admin, params):
    # Every "All ___" select option submits "" for its int-typed filter; this must
    # not 422 (same tolerance as the pre-existing category_id handling).
    response = web_admin.get("/assets", params=params, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "Unprocessable" not in response.text


@pytest.mark.parametrize(
    "requested, expected",
    [("25", 25), ("50", 50), ("100", 100), ("999", 100), ("", 25), ("abc", 25)],
)
def test_per_page_choices_and_clamp(web_admin, requested, expected):
    response = web_admin.get(
        "/assets", params={"per_page": requested}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert f'<option value="{expected}" selected>{expected}</option>' in response.text


def test_pagination_preserves_filters_and_per_page(web_admin):
    location_id = _location_id(web_admin, "Preserve HQ")
    for i in range(3):
        create_asset(web_admin, name=f"Paged {i}", location_id=location_id)

    response = web_admin.get(
        "/assets",
        params={"location_id": location_id, "per_page": "2"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert f"location_id={location_id}" in response.text
    assert "per_page=2" in response.text
    # Jinja escapes "&" to "&amp;" inside the hx-get attribute, so the next-page link's
    # own "page=2" is preceded by ";" (from "&amp;"), not by "per_" as in "per_page=2".
    assert ";page=2" in response.text


def test_export_csv_link_carries_applied_filters(web_admin):
    location_id = _location_id(web_admin, "Export HQ")
    create_asset(web_admin, name="Exportable", location_id=location_id)

    response = web_admin.get(
        "/assets", params={"location_id": location_id}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert f'/api/v1/export/assets.csv?location_id={location_id}' in response.text


# --- ux-review-2026-07 C2/C3: filter race fix + loading feedback -----------------


def test_assets_filter_bar_carries_hx_sync(web_admin):
    # Every element that can trigger a table swap (search, each select, brand,
    # per-page) must synchronize on the same "#asset-filters:replace" coordinator
    # so a stale response from an earlier request can never overwrite a later one.
    response = web_admin.get("/assets")
    assert response.status_code == 200
    body = response.text
    assert body.count('hx-sync="#asset-filters:replace"') >= 8
    # search input, status/category/location/company/source/condition selects,
    # brand input, and per-page select all carry it.
    assert 'name="q"' in body and 'hx-sync="#asset-filters:replace"' in body
    assert 'id="per_page"' in body


def test_assets_pagination_carries_hx_sync(web_admin):
    for i in range(30):
        create_asset(web_admin, name=f"Page filler {i}")
    response = web_admin.get("/assets", params={"per_page": "25"}, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'hx-sync="#asset-filters:replace"' in response.text


def test_assets_filter_bar_has_spinner_indicator(web_admin):
    response = web_admin.get("/assets")
    assert response.status_code == 200
    body = response.text
    assert 'id="assets-spinner"' in body
    assert 'class="spinner htmx-indicator' in body
    assert 'hx-indicator="#assets-table, #assets-spinner"' in body


def test_assets_table_container_is_busy_dim(web_admin):
    response = web_admin.get("/assets", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert 'id="assets-table"' in response.text
    assert "busy-dim" in response.text


# --- per-category type icons -----------------------------------------------------


def test_assets_table_renders_category_icon(web_admin):
    # The Type cell pairs the category name with an inline lucide-style svg. A
    # default "Laptop" asset gets the laptop glyph.
    create_asset(web_admin, name="Iconic Laptop")
    response = web_admin.get("/assets", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    assert "Iconic Laptop" in body
    assert '<span class="inline-flex items-center gap-1.5">' in body
    assert "<svg" in body
    assert "M20 16V7a2 2" in body  # laptop glyph path fragment


def test_assets_table_custom_category_uses_fallback_icon(web_admin):
    # A user-created category (created here via the admin lookup service) has no
    # bespoke glyph, so the Type cell must still render the generic box fallback.
    resp = web_admin.post("/api/v1/categories", json={"name": "Weather Balloon"})
    assert resp.status_code == 201, resp.text
    cat_id = resp.json()["id"]
    create_asset(web_admin, name="Custom Cat Asset", category_id=cat_id)

    response = web_admin.get("/assets", headers={"HX-Request": "true"})
    assert response.status_code == 200
    body = response.text
    assert "Custom Cat Asset" in body
    assert "m3.3 7 8.7 5 8.7-5" in body  # generic 'box' fallback glyph fragment


def test_assign_modal_submit_button_has_spinner(web_admin):
    asset = create_asset(web_admin, name="Spinner Target")
    person = create_person(web_admin, full_name="Grace Hopper", email="grace@example.com")

    response = web_admin.get(f"/assets/{asset['id']}/assign")
    assert response.status_code == 200
    body = response.text
    assert '<span class="spinner htmx-indicator"></span>' in body
    assert "Assign" in body
    # sanity: the person we created is offered in the picker
    assert person["full_name"] in body


def test_status_tabs_keep_secondary_filters_and_page_size(web_admin):
    location_id = _location_id(web_admin, "Filter workspace")
    create_asset(web_admin, name="Workspace match", brand="Apple", location_id=location_id)
    create_asset(web_admin, name="Workspace elsewhere", brand="Apple")
    params = {"q": "Workspace", "status": "in_stock", "brand": "Apple",
              "location_id": str(location_id), "per_page": "50"}
    body = web_admin.get("/assets", params=params).text
    form = re.search(r'<form id="asset-filters".*?</form>', body, re.DOTALL).group()
    radios = re.findall(r'<input type="radio"[^>]+>', form)
    assert len(radios) == 7
    selected = [radio for radio in radios if "checked" in radio]
    assert len(selected) == 1 and 'value="in_stock"' in selected[0]
    for radio in radios:
        assert 'hx-include="closest form, #per_page"' in radio
        assert 'hx-sync="#asset-filters:replace"' in radio
    secondary = re.search(r'<details class="secondary-filters"[^>]*>.*?</details>', form, re.DOTALL)
    assert secondary and "open" in secondary.group().split(">", 1)[0]
    for field in ("category_id", "location_id", "company_id", "source", "condition", "brand",
                  "attention"):
        assert f'name="{field}"' in secondary.group()
    response = web_admin.get("/assets", params=params, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "Workspace match" in response.text and "Workspace elsewhere" not in response.text
    pushed = parse_qs(urlsplit(response.headers["HX-Push-Url"]).query)
    assert all(pushed[key] == [value] for key, value in params.items())
    assert 'id="assets-export-link" hx-swap-oob="true"' in response.text


def test_secondary_filters_collapsed_until_needed_and_asset_identity_grouped(web_admin):
    asset = create_asset(web_admin, name="Workspace laptop")
    body = web_admin.get("/assets").text
    details_tag = re.search(r'<details class="secondary-filters"[^>]*>', body).group()
    assert "open" not in details_tag
    name_cell = re.search(r'<td[^>]+data-col="name".*?</td>', body, re.DOTALL).group()
    assert "Workspace laptop" in name_cell and asset["asset_tag"] in name_cell
    assert "font-mono" in name_cell
    assert 'x-show="!cols[\'tag\']"' in name_cell
