"""HTML smoke tests for the server-rendered web UI (session-cookie auth)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import Category, User
from app.services.auth import hash_password
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD

VIEWER_EMAIL = "viewer@test.local"
VIEWER_PASSWORD = "viewer-test-password"


def web_login(client: TestClient, email: str, password: str):
    return client.post(
        "/login", data={"email": email, "password": password}, follow_redirects=False
    )


@pytest.fixture()
def web_admin(client):
    response = web_login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"
    return client

@pytest.fixture()
def web_viewer(client, db):
    db.add(User(email=VIEWER_EMAIL, password_hash=hash_password(VIEWER_PASSWORD),
                role="viewer"))
    db.commit()
    viewer = TestClient(app)
    response = web_login(viewer, VIEWER_EMAIL, VIEWER_PASSWORD)
    assert response.status_code == 303, response.text
    return viewer


def test_anonymous_root_redirects_to_login(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_page_renders(client):
    response = client.get("/login")
    assert response.status_code == 200
    assert "Sign in" in response.text


def test_login_rejects_bad_credentials(client):
    response = client.post("/login", data={"email": ADMIN_EMAIL, "password": "wrong"})
    assert response.status_code == 401
    assert "Invalid email or password." in response.text


def test_login_flow_reaches_dashboard(web_admin):
    response = web_admin.get("/")
    assert response.status_code == 200
    assert "Dashboard" in response.text
    assert "Total assets" in response.text


@pytest.mark.parametrize("path", ["/assets", "/people", "/licenses", "/integrations",
                                  "/settings"])
def test_pages_render_for_admin(web_admin, path):
    response = web_admin.get(path)
    assert response.status_code == 200
    assert "Asset Manager" in response.text


def test_logout_clears_session(web_admin):
    response = web_admin.post("/logout", follow_redirects=False)
    assert response.status_code == 303
    response = web_admin.get("/", follow_redirects=False)
    assert response.status_code == 303


def test_asset_create_via_web_form(web_admin, db):
    category_id = db.scalar(select(Category.id).where(Category.name == "Laptop"))
    response = web_admin.post(
        "/assets/new",
        data={"name": "Web Test MacBook", "category_id": str(category_id),
              "status": "in_stock", "currency": "USD"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith("/assets/")

    listing = web_admin.get("/assets")
    assert listing.status_code == 200
    assert "Web Test MacBook" in listing.text

    detail = web_admin.get(response.headers["location"])
    assert detail.status_code == 200
    assert "Web Test MacBook" in detail.text
    assert "IT-" in detail.text  # auto-generated asset tag


def test_asset_form_validation_error_rerenders(web_admin):
    response = web_admin.post("/assets/new", data={"name": "", "category_id": ""})
    assert response.status_code == 422
    assert "New asset" in response.text


def test_htmx_search_returns_partial_only(web_admin, db):
    category_id = db.scalar(select(Category.id).where(Category.name == "Monitor"))
    web_admin.post(
        "/assets/new",
        data={"name": "Partial Probe Display", "category_id": str(category_id)},
        follow_redirects=False,
    )
    response = web_admin.get(
        "/assets", params={"q": "Partial Probe"}, headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert "Partial Probe Display" in response.text
    assert "<html" not in response.text
    assert "<aside" not in response.text  # no sidebar in the fragment


def test_htmx_search_tolerates_empty_filter_params(web_admin):
    # The filter selects submit empty strings ("All statuses"/"All categories");
    # these must not 422 out of the int-typed category filter.
    response = web_admin.get(
        "/assets",
        params={"q": "anything", "status": "", "category_id": ""},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert "Unprocessable" not in response.text


def test_viewer_settings_mutation_forbidden(web_viewer):
    response = web_viewer.post(
        "/settings/users",
        data={"email": "sneaky@test.local", "password": "password123", "role": "admin"},
    )
    assert response.status_code == 403


def test_viewer_cannot_open_asset_form(web_viewer):
    assert web_viewer.get("/assets/new").status_code == 403


def test_viewer_can_browse_read_only(web_viewer):
    response = web_viewer.get("/assets")
    assert response.status_code == 200
    assert "New asset" not in response.text  # mutation button hidden


def test_settings_users_tab_hidden_from_viewer(web_viewer):
    response = web_viewer.get("/settings/tabs/users")
    assert response.status_code == 403


def test_unknown_asset_renders_html_404(web_admin):
    response = web_admin.get("/assets/999999")
    assert response.status_code == 404
    assert "Error 404" in response.text


def test_api_still_returns_problem_json(client):
    response = client.get("/api/v1/assets")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")
