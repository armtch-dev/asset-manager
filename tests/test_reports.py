"""Lost/stolen device reports: durable history behind the public QR report flow."""

import pytest
from fastapi.exceptions import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.main import app
from app.models import Asset, AuditLog, StolenReport, User, utcnow
from app.services import reports as service
from app.services.auth import Actor, hash_password
from tests.helpers import create_asset

DISMISS_ACTOR = Actor(kind="user", id=1, label="admin@test.local", role="admin")


def _report_asset(client, tag: str, **contact):
    response = client.post(f"/t/{tag}/report", data=contact)
    assert response.status_code == 200, response.text
    return response


def _file_report(admin_client, client, db, **contact) -> StolenReport:
    """Create an asset, file a public report against it, return that report row."""
    result = create_asset(admin_client)
    _report_asset(client, result["asset_tag"], **contact)
    return _rows(db, result["id"])[0]


def _report_audits(db, report_id: int) -> list[AuditLog]:
    return list(
        db.scalars(
            select(AuditLog)
            .where(AuditLog.entity_type == "report", AuditLog.entity_id == report_id)
            .order_by(AuditLog.id.asc())
        ).all()
    )


def _rows(db, asset_id: int) -> list[StolenReport]:
    return list(
        db.scalars(
            select(StolenReport)
            .where(StolenReport.asset_id == asset_id)
            .order_by(StolenReport.id.asc())
        ).all()
    )


def web_viewer_client(db) -> TestClient:
    db.add(User(email="reports-viewer@test.local",
                password_hash=hash_password("viewer-pw"), role="viewer"))
    db.commit()
    viewer = TestClient(app)
    response = viewer.post("/login", data={"email": "reports-viewer@test.local",
                                           "password": "viewer-pw"},
                           follow_redirects=False)
    assert response.status_code == 303, response.text
    return viewer


# --- Public report -> history row -----------------------------------------------------


def test_public_report_creates_open_row_with_sanitized_contact(admin_client, client, db):
    result = create_asset(admin_client)
    _report_asset(client, result["asset_tag"], reporter_name="  Jane Doe  ",
                  reporter_email="  jane@example.com  ", reporter_phone="  555-1234  ")

    rows = _rows(db, result["id"])
    assert len(rows) == 1
    report = rows[0]
    assert report.status == "open"
    assert report.reporter_name == "Jane Doe"
    assert report.reporter_email == "jane@example.com"
    assert report.reporter_phone == "555-1234"
    assert report.reported_at is not None
    assert report.dismissed_at is None and report.dismissed_by is None


def test_public_report_without_contact_stores_nulls(admin_client, client, db):
    result = create_asset(admin_client)
    _report_asset(client, result["asset_tag"], reporter_name="   ", reporter_email="")

    report = _rows(db, result["id"])[0]
    assert (report.reporter_name, report.reporter_email, report.reporter_phone) == (
        None, None, None
    )


def test_already_reported_branch_creates_no_second_row(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag, reporter_name="First Finder")

    second = client.post(f"/t/{tag}/report", data={"reporter_name": "Second Finder"})
    assert second.status_code == 200
    assert "already been reported" in second.text

    rows = _rows(db, asset_id)
    assert len(rows) == 1
    assert rows[0].reporter_name == "First Finder"


# --- Dismissal ------------------------------------------------------------------------


def test_dismiss_closes_rows_clears_flag_and_audits(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag)

    before_audits = db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.entity_id == asset_id)
    )
    service.dismiss_report_for_asset(db, asset_id, DISMISS_ACTOR)

    report = _rows(db, asset_id)[0]
    db.refresh(report)
    assert report.status == "dismissed"
    assert report.dismissed_at is not None
    assert report.dismissed_by == "admin@test.local"

    asset = db.get(Asset, asset_id)
    db.refresh(asset)
    assert "stolen_report" not in (asset.custom_fields or {})

    after_audits = db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.entity_id == asset_id)
    )
    assert after_audits == before_audits + 1


def test_dismiss_is_a_no_op_without_a_report(admin_client, db):
    asset_id = create_asset(admin_client)["id"]
    before = db.scalar(select(func.count()).select_from(AuditLog))
    service.dismiss_report_for_asset(db, asset_id, DISMISS_ACTOR)
    assert db.scalar(select(func.count()).select_from(AuditLog)) == before


def test_re_report_after_dismissal_creates_a_second_row(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag, reporter_name="First Finder")
    service.dismiss_report_for_asset(db, asset_id, DISMISS_ACTOR)
    _report_asset(client, tag, reporter_name="Second Finder")

    rows = _rows(db, asset_id)
    assert [(r.status, r.reporter_name) for r in rows] == [
        ("dismissed", "First Finder"),
        ("open", "Second Finder"),
    ]


def test_web_dismiss_route_still_redirects_and_closes_rows(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag)

    dismissed = admin_client.post(f"/assets/{asset_id}/dismiss-report")
    assert dismissed.status_code == 200
    assert dismissed.headers["HX-Redirect"] == f"/assets/{asset_id}"

    report = _rows(db, asset_id)[0]
    db.refresh(report)
    assert report.status == "dismissed"


# --- Service listing ------------------------------------------------------------------


def _seed_reports(db, admin_client, count: int) -> list[int]:
    asset_ids = []
    for index in range(count):
        asset_id = create_asset(admin_client, name=f"Device {index}")["id"]
        db.add(
            StolenReport(
                asset_id=asset_id,
                reported_at=utcnow().replace(microsecond=index),
                status="open",
            )
        )
        asset_ids.append(asset_id)
    db.commit()
    return asset_ids


def test_list_reports_is_newest_first(admin_client, db):
    _seed_reports(db, admin_client, 3)
    items, total = service.list_reports(db, page=1, per_page=25)
    assert total == 3
    assert [item.id for item in items] == sorted((item.id for item in items), reverse=True)
    assert all(item.asset is not None for item in items)  # eager-loaded


def test_list_reports_paginates(admin_client, db):
    _seed_reports(db, admin_client, 5)
    first, total = service.list_reports(db, page=1, per_page=2)
    second, _ = service.list_reports(db, page=2, per_page=2)
    third, _ = service.list_reports(db, page=3, per_page=2)
    assert total == 5
    assert len(first) == 2 and len(second) == 2 and len(third) == 1
    assert {r.id for r in first} & {r.id for r in second} == set()


# --- Service: single report + notes ----------------------------------------------------


def test_get_report_returns_the_row_with_its_asset(admin_client, client, db):
    report = _file_report(admin_client, client, db, reporter_name="Jane Doe")
    fetched = service.get_report(db, report.id)
    assert fetched.id == report.id
    assert fetched.asset is not None
    assert fetched.asset.name == "MacBook Pro 14"


def test_get_report_404s_for_an_unknown_id(db):
    with pytest.raises(HTTPException) as exc:
        service.get_report(db, 9999)
    assert exc.value.status_code == 404


def test_update_notes_strips_saves_and_audits(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    updated = service.update_report_notes(
        db, report.id, "  Police reference AB-1234  ", DISMISS_ACTOR
    )
    assert updated.notes == "Police reference AB-1234"

    entries = _report_audits(db, report.id)
    assert len(entries) == 1
    assert entries[0].action == "update"
    assert entries[0].diff["before"] == {"notes": None}
    assert entries[0].diff["after"] == {"notes": "Police reference AB-1234"}


def test_update_notes_treats_blank_as_none(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    service.update_report_notes(db, report.id, "Something", DISMISS_ACTOR)
    assert service.update_report_notes(db, report.id, "   \n ", DISMISS_ACTOR).notes is None
    assert _report_audits(db, report.id)[-1].diff["after"] == {"notes": None}


def test_update_notes_caps_length(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    updated = service.update_report_notes(
        db, report.id, "x" * (service.NOTES_MAX_LENGTH + 500), DISMISS_ACTOR
    )
    assert len(updated.notes) == service.NOTES_MAX_LENGTH


def test_update_notes_with_no_change_skips_the_audit(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    service.update_report_notes(db, report.id, "Same note", DISMISS_ACTOR)
    before = len(_report_audits(db, report.id))

    service.update_report_notes(db, report.id, "  Same note  ", DISMISS_ACTOR)
    assert len(_report_audits(db, report.id)) == before
    assert db.get(StolenReport, report.id).notes == "Same note"


def test_update_notes_404s_for_an_unknown_report(db):
    with pytest.raises(HTTPException) as exc:
        service.update_report_notes(db, 9999, "note", DISMISS_ACTOR)
    assert exc.value.status_code == 404


# --- Admin tab ------------------------------------------------------------------------


def test_admin_tab_shows_empty_state(admin_client):
    page = admin_client.get("/admin/tabs/reports")
    assert page.status_code == 200
    assert "public QR tag pages land here" in page.text
    assert "btn-primary" not in page.text  # admins never file reports themselves


def test_admin_tab_accepts_a_page_param(admin_client, db):
    _seed_reports(db, admin_client, 3)
    page = admin_client.get("/admin/tabs/reports", params={"page": 2})
    assert page.status_code == 200
    assert "reports-wrap" in page.text


def test_admin_tab_lists_rows_and_dismiss_works(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag, reporter_name="Jane Doe", reporter_phone="555-1234")

    page = admin_client.get("/admin/tabs/reports")
    assert page.status_code == 200
    assert tag in page.text
    assert "Jane Doe · 555-1234" in page.text
    assert ">Open<" in page.text
    assert f"/admin/reports/assets/{asset_id}/dismiss" in page.text

    dismissed = admin_client.post(f"/admin/reports/assets/{asset_id}/dismiss")
    assert dismissed.status_code == 200
    assert ">Dismissed<" in dismissed.text
    assert f"/admin/reports/assets/{asset_id}/dismiss" not in dismissed.text
    assert "admin@test.local" in dismissed.text

    report = _rows(db, asset_id)[0]
    db.refresh(report)
    assert report.status == "dismissed"


def test_admin_page_renders_reports_tab(admin_client):
    page = admin_client.get("/admin?tab=reports")
    assert page.status_code == 200
    assert "Reports" in page.text


def test_admin_tab_rows_open_the_modal_without_breaking_dismiss(admin_client, client, db):
    report = _file_report(admin_client, client, db, reporter_name="Jane Doe")

    page = admin_client.get("/admin/tabs/reports")
    assert page.status_code == 200
    assert f'hx-get="/admin/reports/{report.id}?page=1"' in page.text
    assert "cursor-pointer" in page.text
    # The Dismiss button consumes its own click so the row's hx-get never fires.
    assert 'hx-trigger="click consume"' in page.text
    # The reporter cell stays truncated but carries the full value as a tooltip.
    assert 'title="Jane Doe"' in page.text
    assert "truncate" in page.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/admin/tabs/reports"),
        ("post", "/admin/reports/assets/1/dismiss"),
        ("get", "/admin/reports/1"),
        ("post", "/admin/reports/1/notes"),
    ],
)
def test_admin_reports_forbidden_for_viewer(client, db, method, path):
    viewer = web_viewer_client(db)
    assert getattr(viewer, method)(path).status_code == 403


# --- Report modal ---------------------------------------------------------------------

LONG_EMAIL = "yasmin.shah.reporting@a-very-long-corporate-domain.example.com"
LONG_PHONE = "+1 (236) 863-0114 ext. 2201"


def test_report_modal_shows_every_field_untruncated(admin_client, client, db):
    report = _file_report(admin_client, client, db, reporter_name="Jane Doe",
                          reporter_email=LONG_EMAIL, reporter_phone=LONG_PHONE)

    modal = admin_client.get(f"/admin/reports/{report.id}")
    assert modal.status_code == 200
    assert f"Report · {report.asset.asset_tag}" in modal.text
    assert f'href="/assets/{report.asset_id}"' in modal.text
    assert "MacBook Pro 14" in modal.text
    # The contact that the table cuts off is shown in full, one line per field.
    assert "Jane Doe" in modal.text
    assert f'href="mailto:{LONG_EMAIL}"' in modal.text
    assert f'href="tel:{LONG_PHONE}"' in modal.text
    assert "break-all" in modal.text  # long values wrap instead of clipping
    assert ">Open<" in modal.text
    assert report.reported_at.strftime("%H:%M") in modal.text
    # Notes editor + the dismiss shortcut for an open report.
    assert f'hx-post="/admin/reports/{report.id}/notes?page=1"' in modal.text
    assert "Save notes" in modal.text
    assert f"/admin/reports/assets/{report.asset_id}/dismiss" in modal.text


def test_report_modal_shows_dismissal_attribution(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    admin_client.post(f"/admin/reports/assets/{report.asset_id}/dismiss")

    modal = admin_client.get(f"/admin/reports/{report.id}")
    assert ">Dismissed<" in modal.text
    assert "admin@test.local" in modal.text
    assert "/dismiss" not in modal.text  # nothing left to dismiss


def test_report_modal_404s_for_an_unknown_report(admin_client):
    assert admin_client.get("/admin/reports/9999").status_code == 404


def test_report_modal_notes_round_trip(admin_client, client, db):
    report = _file_report(admin_client, client, db)

    saved = admin_client.post(f"/admin/reports/{report.id}/notes",
                              data={"notes": "  Recovered by IT  "})
    assert saved.status_code == 200
    assert "Notes saved." in saved.text
    assert "Recovered by IT" in saved.text  # re-rendered modal, prefilled
    db.refresh(report)
    assert report.notes == "Recovered by IT"

    reopened = admin_client.get(f"/admin/reports/{report.id}")
    assert "Recovered by IT" in reopened.text
    assert "Notes saved." not in reopened.text  # confirmation is not sticky

    cleared = admin_client.post(f"/admin/reports/{report.id}/notes", data={"notes": "  "})
    assert cleared.status_code == 200
    db.refresh(report)
    assert report.notes is None


def test_dismiss_from_the_modal_closes_it_and_refreshes_the_tab(admin_client, client, db):
    report = _file_report(admin_client, client, db)

    dismissed = admin_client.post(f"/admin/reports/assets/{report.asset_id}/dismiss?page=1")
    assert dismissed.status_code == 200
    # Out-of-band swap empties #modal; the body is the refreshed reports tab.
    assert '<div id="modal" hx-swap-oob="true"></div>' in dismissed.text
    assert 'id="reports-wrap"' in dismissed.text
    assert ">Dismissed<" in dismissed.text
    db.refresh(report)
    assert report.status == "dismissed"


# --- API ------------------------------------------------------------------------------


def test_api_list_reports(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag, reporter_email="jane@example.com")

    response = admin_client.get("/api/v1/reports")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["asset_id"] == asset_id
    assert item["asset_tag"] == tag
    assert item["asset_name"] == "MacBook Pro 14"
    assert item["reporter_email"] == "jane@example.com"
    assert item["status"] == "open"


def test_api_list_reports_paginates_newest_first(admin_client, db):
    _seed_reports(db, admin_client, 3)
    body = admin_client.get("/api/v1/reports", params={"page": 1, "per_page": 2}).json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["items"][0]["id"] > body["items"][1]["id"]


def test_api_dismiss_closes_rows(admin_client, client, db):
    result = create_asset(admin_client)
    tag, asset_id = result["asset_tag"], result["id"]
    _report_asset(client, tag)

    response = admin_client.post(f"/api/v1/reports/assets/{asset_id}/dismiss")
    assert response.status_code == 204, response.text

    report = _rows(db, asset_id)[0]
    db.refresh(report)
    assert report.status == "dismissed"
    asset = db.get(Asset, asset_id)
    db.refresh(asset)
    assert "stolen_report" not in (asset.custom_fields or {})


def test_api_dismiss_unknown_asset_404(admin_client):
    assert admin_client.post("/api/v1/reports/assets/9999/dismiss").status_code == 404


def test_api_get_report(admin_client, client, db):
    report = _file_report(admin_client, client, db, reporter_name="Jane Doe",
                          reporter_email="jane@example.com")

    response = admin_client.get(f"/api/v1/reports/{report.id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == report.id
    assert body["asset_id"] == report.asset_id
    assert body["asset_tag"] == report.asset.asset_tag
    assert body["asset_name"] == "MacBook Pro 14"
    assert body["reporter_name"] == "Jane Doe"
    assert body["reporter_email"] == "jane@example.com"
    assert body["status"] == "open"
    assert body["notes"] is None


def test_api_get_report_404(admin_client):
    assert admin_client.get("/api/v1/reports/9999").status_code == 404


def test_api_list_reports_includes_notes(admin_client, client, db):
    report = _file_report(admin_client, client, db)
    service.update_report_notes(db, report.id, "Filed with police", DISMISS_ACTOR)

    body = admin_client.get("/api/v1/reports").json()
    assert body["items"][0]["notes"] == "Filed with police"


def test_api_patch_report_notes(admin_client, client, db):
    report = _file_report(admin_client, client, db)

    response = admin_client.patch(f"/api/v1/reports/{report.id}",
                                  json={"notes": "  Filed with police  "})
    assert response.status_code == 200, response.text
    assert response.json()["notes"] == "Filed with police"
    db.refresh(report)
    assert report.notes == "Filed with police"
    assert _report_audits(db, report.id)[-1].action == "update"

    cleared = admin_client.patch(f"/api/v1/reports/{report.id}", json={"notes": ""})
    assert cleared.status_code == 200
    assert cleared.json()["notes"] is None


def test_api_patch_report_404(admin_client):
    assert admin_client.patch("/api/v1/reports/9999", json={"notes": "x"}).status_code == 404


def test_api_reports_forbidden_for_viewer(viewer_client, admin_client, client):
    tag = create_asset(admin_client)["asset_tag"]
    _report_asset(client, tag)
    assert viewer_client.get("/api/v1/reports").status_code == 403
    assert viewer_client.post("/api/v1/reports/assets/1/dismiss").status_code == 403
    assert viewer_client.get("/api/v1/reports/1").status_code == 403
    assert viewer_client.patch("/api/v1/reports/1", json={"notes": "x"}).status_code == 403
