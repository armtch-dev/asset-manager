"""Web-level tests for the assets list filter bar, pagination, and per-page control."""

import pytest

from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD
from tests.helpers import create_asset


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
