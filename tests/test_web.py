"""HTML smoke tests for the server-rendered web UI (session-cookie auth)."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import AuditLog, Category, Integration, SyncRun, User
from app.services.auth import hash_password
from app.web import templates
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
                                  "/admin"])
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
    assert "AT-" in detail.text  # auto-generated asset tag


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


def test_viewer_admin_mutation_forbidden(web_viewer):
    response = web_viewer.post(
        "/admin/users",
        data={"email": "sneaky@test.local", "password": "password123", "role": "admin"},
    )
    assert response.status_code == 403


def test_viewer_cannot_open_asset_form(web_viewer):
    assert web_viewer.get("/assets/new").status_code == 403


def test_viewer_cannot_read_sync_diagnostics_in_page_or_poll(db, web_viewer):
    feed = Integration(name="JumpCloud", provider="jumpcloud")
    run = SyncRun(integration=feed, status="success", log="Private sync details")
    db.add(run)
    db.commit()
    for url in ("/integrations", f"/integrations/runs/{run.id}/row"):
        response = web_viewer.get(url)
        assert response.status_code == 200
        assert f'id="run-{run.id}"' in response.text
        assert run.log not in response.text


def test_viewer_can_browse_read_only(web_viewer):
    response = web_viewer.get("/assets")
    assert response.status_code == 200
    assert "New asset" not in response.text  # mutation button hidden


def test_admin_tabs_forbidden_for_viewer(web_viewer):
    response = web_viewer.get("/admin/tabs/users")
    assert response.status_code == 403


# --- Admin portal ------------------------------------------------------------------


def create_web_user(admin_client: TestClient, db, email: str, password: str,
                    role: str = "viewer") -> int:
    response = admin_client.post(
        "/admin/users", data={"email": email, "password": password, "role": role}
    )
    assert response.status_code == 200, response.text
    user_id = db.scalar(select(User.id).where(User.email == email))
    assert user_id is not None
    return user_id


def latest_user_audit(db, user_id: int):
    return db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "user", AuditLog.entity_id == user_id)
        .order_by(AuditLog.id.desc())
    ).first()


def admin_user_id(db) -> int:
    return db.scalar(select(User.id).where(User.email == ADMIN_EMAIL))


def test_settings_redirects_to_admin(web_admin):
    response = web_admin.get("/settings", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/admin"

    response = web_admin.get("/settings", params={"tab": "users"}, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/admin?tab=users"

    # Old per-kind lookup tabs land on the consolidated Lookups tab.
    response = web_admin.get("/settings", params={"tab": "vendors"}, follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/admin?tab=lookups&kind=vendors"


def test_viewer_gets_403_page_on_admin_get(web_viewer):
    response = web_viewer.get("/admin")
    assert response.status_code == 403
    assert "Error 403" in response.text


def test_admin_creation_forms_default_to_viewer(web_admin):
    for path in ("/admin", "/admin?tab=tokens"):
        body = web_admin.get(path).text
        role = body.split('id="new-role"', 1)[1].split("</select>", 1)[0]
        assert 'value="viewer" selected' in role
        assert 'value="admin"' in role and role.count("selected") == 1


def test_empty_search_recovery(web_viewer):
    for path in ("/assets", "/people", "/licenses"):
        assert "Clear search and filters" not in web_viewer.get(path).text
        result = web_viewer.get(path + "?q=missing", headers={"HX-Request": "true"})
        assert result.status_code == 200
        assert 'role="region"' in result.text and 'tabindex="0"' in result.text
        assert f'href="{path}"' in result.text and "Clear search and filters" in result.text


def test_sidebar_admin_group_only_for_admins(web_admin, web_viewer):
    admin_home = web_admin.get("/")
    assert 'href="/admin"' in admin_home.text
    assert ">Admin<" in admin_home.text

    viewer_home = web_viewer.get("/")
    assert viewer_home.status_code == 200
    assert 'href="/admin"' not in viewer_home.text


def test_role_change_works_and_is_audited(web_admin, db):
    user_id = create_web_user(web_admin, db, "promote@test.local", "password123")

    response = web_admin.post(f"/admin/users/{user_id}/role", data={"role": "admin"})
    assert response.status_code == 200
    assert "promote@test.local is now an admin." in response.text

    db.expire_all()
    assert db.get(User, user_id).role == "admin"
    entry = latest_user_audit(db, user_id)
    assert entry is not None and entry.action == "update"
    assert entry.diff["after"] == {"role": "admin"}


def test_admin_cannot_change_own_role(web_admin, db):
    response = web_admin.post(f"/admin/users/{admin_user_id(db)}/role",
                              data={"role": "viewer"})
    assert response.status_code == 409
    assert "You cannot change your own role." in response.text
    db.expire_all()
    assert db.scalar(select(User.role).where(User.email == ADMIN_EMAIL)) == "admin"


def test_admin_cannot_deactivate_self(web_admin, db):
    response = web_admin.post(f"/admin/users/{admin_user_id(db)}/deactivate")
    assert response.status_code == 409
    assert "You cannot deactivate your own account." in response.text
    db.expire_all()
    assert db.scalar(select(User.is_active).where(User.email == ADMIN_EMAIL)) is True


def test_deactivated_user_cannot_log_in_until_reactivated(web_admin, db):
    email, password = "benched@test.local", "password123"
    user_id = create_web_user(web_admin, db, email, password)

    response = web_admin.post(f"/admin/users/{user_id}/deactivate")
    assert response.status_code == 200
    assert f"{email} deactivated." in response.text
    entry = latest_user_audit(db, user_id)
    assert entry.diff["after"] == {"is_active": False}

    blocked = TestClient(app)
    assert web_login(blocked, email, password).status_code == 401

    response = web_admin.post(f"/admin/users/{user_id}/reactivate")
    assert response.status_code == 200
    restored = TestClient(app)
    assert web_login(restored, email, password).status_code == 303


def test_admin_set_password_flow(web_admin, db):
    email, old_password, new_password = "rotate@test.local", "old-password-1", "new-password-2"
    user_id = create_web_user(web_admin, db, email, old_password)

    response = web_admin.post(f"/admin/users/{user_id}/password",
                              data={"password": new_password})
    assert response.status_code == 200
    assert f"Password for {email} updated." in response.text
    assert new_password not in response.text  # never echoed back
    entry = latest_user_audit(db, user_id)
    assert entry.action == "update"
    assert entry.diff["after"] == {"password_set": True}

    stale = TestClient(app)
    assert web_login(stale, email, old_password).status_code == 401
    fresh = TestClient(app)
    assert web_login(fresh, email, new_password).status_code == 303


def test_admin_set_password_rejects_short_password(web_admin, db):
    user_id = create_web_user(web_admin, db, "shortpw@test.local", "password123")
    response = web_admin.post(f"/admin/users/{user_id}/password", data={"password": "tiny"})
    assert response.status_code == 422
    assert "at least 8 characters" in response.text


def test_unknown_asset_renders_html_404(web_admin):
    response = web_admin.get("/assets/999999")
    assert response.status_code == 404
    assert "Error 404" in response.text


def test_api_still_returns_problem_json(client):
    response = client.get("/api/v1/assets")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/problem+json")


# --- ux-review-2026-07 C2/C3: other filter groups get the same race fix ---------


def test_people_filter_bar_carries_hx_sync(web_admin):
    response = web_admin.get("/people")
    assert response.status_code == 200
    body = response.text
    assert body.count('hx-sync="#people-filters:replace"') >= 2
    assert 'id="people-spinner"' in body


def test_licenses_filter_bar_carries_hx_sync(web_admin):
    response = web_admin.get("/licenses")
    assert response.status_code == 200
    body = response.text
    assert body.count('hx-sync="#license-filters:replace"') >= 2
    assert 'id="licenses-spinner"' in body


def test_audit_tab_filter_carries_hx_sync(web_admin):
    response = web_admin.get("/admin/tabs/audit")
    assert response.status_code == 200
    body = response.text
    assert 'hx-sync="#audit-wrap:replace"' in body
    assert 'id="audit-spinner"' in body


def _web_asset(web_admin, db, name: str) -> int:
    """Create an asset through the web form and return its id."""
    category_id = db.scalar(select(Category.id).where(Category.name == "Laptop"))
    response = web_admin.post(
        "/assets/new",
        data={"name": name, "category_id": str(category_id), "status": "in_stock",
              "currency": "USD"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return int(response.headers["location"].rsplit("/", 1)[1])


def test_audit_tab_shows_entity_names_and_humanized_fields(web_admin, db):
    asset_id = _web_asset(web_admin, db, "Audited Laptop")
    category_id = db.scalar(select(Category.id).where(Category.name == "Laptop"))
    web_admin.post(
        f"/assets/{asset_id}/edit",
        data={"name": "Audited Laptop", "category_id": str(category_id),
              "status": "in_repair", "currency": "USD"},
        follow_redirects=False,
    )

    body = web_admin.get("/admin/tabs/audit").text
    assert f'href="/assets/{asset_id}"' in body  # entity column links the asset
    assert "Audited Laptop" in body  # ...by name, not "Asset #<id>"
    assert "Status" in body  # 'status' humanized in the Changes column
    assert f'#{asset_id}</span>' not in body


def test_dashboard_activity_links_entities_and_labels(web_admin, db):
    asset_id = _web_asset(web_admin, db, "Dashboard Laptop")
    body = web_admin.get("/").text
    assert "Dashboard Laptop" in body
    assert f'href="/assets/{asset_id}"' in body
    assert "Warranty / EOL ≤ 90d" in body
    assert "Past EOL" in body
    assert 'href="/assets?attention=expiring"' in body
    assert "Retired" in body
    assert "End of life" in body


# --- S3 outage banner (base.html) --------------------------------------------

BANNER_TEXT = "Attachment storage (S3) is unreachable"


def _fake_health(monkeypatch, **overrides):
    status = {"backend": "s3", "healthy": False, "error": "AccessDenied", "checked_at": 1.0}
    status.update(overrides)
    monkeypatch.setitem(templates.env.globals, "get_storage_health", lambda: status)


def test_s3_outage_banner_shown_to_admin(web_admin, monkeypatch):
    _fake_health(monkeypatch)
    body = web_admin.get("/").text
    assert BANNER_TEXT in body
    assert "AccessDenied" in body
    assert "Uploads and downloads will fail until this is fixed." in body


def test_s3_outage_banner_hidden_from_viewer(web_viewer, monkeypatch):
    _fake_health(monkeypatch)
    assert BANNER_TEXT not in web_viewer.get("/").text


def test_no_banner_when_s3_is_healthy(web_admin, monkeypatch):
    _fake_health(monkeypatch, healthy=True, error=None)
    assert BANNER_TEXT not in web_admin.get("/").text


def test_no_banner_on_local_backend(web_admin, monkeypatch):
    # A local backend is never "unreachable"; the flag combination can't occur,
    # but the template must key off the backend as well as the health flag.
    _fake_health(monkeypatch, backend="local", healthy=False, error="ignored")
    assert BANNER_TEXT not in web_admin.get("/").text


# --- Customizable list columns (1.0) -------------------------------------------


def _column_page(response) -> str:
    assert response.status_code == 200
    return response.text


def _column_cells(body: str, key: str) -> list[str]:
    """Every <th>/<td> tag in ``body`` that renders catalog column ``key``."""
    return re.findall(rf'<t[hd] [^>]*data-col="{key}"[^>]*>', body, re.DOTALL)


def _assert_catalog_renders(body: str, shown: tuple[str, ...], hidden: tuple[str, ...]) -> None:
    for key in shown + hidden:
        cells = _column_cells(body, key)
        # A header plus one cell per row; the fixtures may list zero rows, so
        # only the <th> is guaranteed.
        assert cells, f"column {key!r} is not rendered"
        for cell in cells:
            assert f"x-show=\"cols['{key}']\"" in cell
            # Opt-in columns ship hidden from the server so they never flash
            # before Alpine boots; default columns must not be pre-hidden.
            assert ('style="display: none"' in cell) is (key in hidden), cell
    # The Columns menu itself: one checkbox per catalog entry plus the reset.
    assert 'aria-controls="column-options"' in body
    assert 'id="column-options" role="group"' in body
    assert ':aria-expanded="open' in body
    assert "Columns" in body
    for key in shown + hidden:
        assert f"setCol('{key}', $event.target.checked)" in body
    assert "resetCols()" in body


def test_assets_list_renders_the_whole_column_catalog(web_admin):
    _assert_catalog_renders(
        _column_page(web_admin.get("/assets")),
        shown=("name", "type", "status", "assignee", "location"),
        hidden=("tag", "eol", "updated", "brand", "model", "serial", "vendor", "company", "condition", "source",
                "purchase_date", "cost", "warranty_expires", "created_at"),
    )


def test_people_list_renders_the_whole_column_catalog(web_admin):
    _assert_catalog_renders(
        _column_page(web_admin.get("/people")),
        shown=("name", "contract", "department", "location", "assets", "status"),
        hidden=("title", "source", "created_at"),
    )


def test_column_state_lives_outside_the_swapped_table(web_admin):
    """The x-data must wrap the table, not sit inside it: htmx replaces
    #assets-table wholesale, and the chosen columns have to survive that."""
    body = _column_page(web_admin.get("/assets"))
    state_at = body.index('x-data=\'columnPrefs("am_columns_assets"')
    assert state_at < body.index('id="assets-table"')
    # The swapped fragment itself carries no column state, only the cells.
    fragment = web_admin.get("/assets", headers={"HX-Request": "true"}).text
    assert "columnPrefs(" not in fragment
    assert 'data-col="brand"' in fragment


def test_people_column_state_lives_outside_the_swapped_table(web_admin):
    body = _column_page(web_admin.get("/people"))
    assert body.index('x-data=\'columnPrefs("am_columns_people"') < body.index('id="people-table"')
    fragment = web_admin.get("/people", headers={"HX-Request": "true"}).text
    assert "columnPrefs(" not in fragment
    assert 'data-col="title"' in fragment


@pytest.mark.parametrize("resource,form", [
    ("assets", "asset-filters"), ("people", "people-filters"), ("licenses", "license-filters"),
])
def test_export_reads_live_filters_outside_table_swaps(web_admin, resource, form):
    page = _column_page(web_admin.get(f"/{resource}?q=Test"))
    assert f'form="{form}" data-export="/api/v1/export/{resource}.csv"' in page
    assert '/static/js/lists.js' in page
    assert ('exportCsv($el, exportColumns())' if resource != "licenses" else 'exportCsv($el)') in page
    fragment = web_admin.get(f"/{resource}?q=Other", headers={"HX-Request": "true"})
    assert "data-export=" not in fragment.text
    assert "q=Other" in fragment.headers["HX-Push-Url"]


def test_wide_tables_scroll_inside_their_card(web_admin):
    """Many columns on must scroll the table, not blow out the page: the card's
    wrapper keeps overflow-x-auto and the table may grow past it (min-w-max)."""
    for path in ("/assets", "/people"):
        body = _column_page(web_admin.get(path))
        assert re.search(r'class="overflow-x-auto">\s*<table class="[^"]*min-w-max', body)


def test_parsed_form_upload_stays_open_for_handler_and_closes_afterward(admin_client, monkeypatch):
    from app.web import assets as asset_routes

    uploaded = []
    original = asset_routes.form_to_dict

    def capture_form(form, **kwargs):
        file = form["unused_upload"].file
        assert not file.closed
        uploaded.append(file)
        return original(form, **kwargs)

    monkeypatch.setattr(asset_routes, "form_to_dict", capture_form)
    response = admin_client.post(
        "/assets/new", data={"name": "Missing category"},
        files={"unused_upload": ("note.txt", b"ignored file", "text/plain")},
    )
    assert response.status_code == 422
    assert len(uploaded) == 1 and uploaded[0].closed
