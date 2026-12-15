from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from app.models import Asset, utcnow
from tests.helpers import category_id, create_asset, create_license, create_person


def test_bulk_preserves_query_filters_separate_from_edits(admin_client):
    selected = create_asset(admin_client, name="Match selected")
    kept = create_asset(admin_client, name="Match kept")
    create_asset(admin_client, name="Unrelated")
    response = admin_client.post("/assets/bulk?q=Match&status=in_stock&per_page=50", data={
        "ids": [selected["id"]], "status": "in_repair",
    }, headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert "Updated 1 asset." in response.text
    assert kept["name"] in response.text
    assert selected["name"] not in response.text
    assert "Unrelated" not in response.text
    query = parse_qs(urlsplit(response.headers["HX-Replace-Url"]).query)
    assert query == {"q": ["Match"], "status": ["in_stock"], "per_page": ["50"], "page": ["1"]}
    assert "q=Match&amp;status=in_stock&amp;per_page=50" in response.text


def test_bulk_delete_clamps_disappearing_last_page(admin_client, db):
    cat = category_id(admin_client)
    rows = [Asset(name=f"Kept {i}", asset_tag=f"PAGE-{i}", category_id=cat) for i in range(26)]
    db.add_all(rows)
    db.commit()
    response = admin_client.post("/assets/bulk-delete?q=Kept&page=2&per_page=25",
                                 data={"ids": [rows[0].id]})
    assert response.status_code == 200
    assert "Deleted 1 asset." in response.text
    assert len(response.context["assets"]) == 25
    assert response.context["page"] == 1
    assert "page=1" in response.headers["HX-Replace-Url"]


def test_bulk_assign_preserves_filtered_empty_result(admin_client):
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    response = admin_client.post("/assets/bulk-assign?status=in_stock&per_page=50", data={
        "ids": [asset["id"]], "person_id": person["id"],
    })
    assert response.status_code == 200
    assert response.context["total"] == 0
    assert response.context["per_page"] == 50
    assert "assigned to Ada" in response.text


def test_dashboard_links_match_counts_and_date_boundaries(admin_client):
    today = utcnow().date()
    dates = {"Past": today - timedelta(days=1), "Today": today,
             "Horizon": today + timedelta(days=90), "Later": today + timedelta(days=91)}
    for name, day in dates.items():
        create_asset(admin_client, name=name, end_of_life_date=str(day))
        create_license(admin_client, software_name=name, renewal_date=str(day))
    create_asset(admin_client, name="WarrantyOnly", warranty_expires=str(today))
    create_asset(admin_client, name="Ended", status="retired", end_of_life_date=str(dates["Past"]),
                 warranty_expires=str(today))
    deleted = create_asset(admin_client, name="Deleted", end_of_life_date=str(dates["Past"]),
                           warranty_expires=str(today))
    admin_client.delete(f"/api/v1/assets/{deleted['id']}")
    create_license(admin_client, software_name="Cancelled", status="cancelled", renewal_date=str(today))
    removed = create_license(admin_client, software_name="Deleted", renewal_date=str(today))
    admin_client.delete(f"/api/v1/licenses/{removed['id']}")
    stats = admin_client.get("/api/v1/stats").json()
    assert stats["assets"]["past_end_of_life"] == 1
    for attention, expected, count in [
        ("past_eol", {"Past"}, stats["assets"]["past_end_of_life"]),
        ("expiring", {"Today", "Horizon", "WarrantyOnly"}, stats["assets"]["expiring_within_90_days"]),
    ]:
        response = admin_client.get("/api/v1/assets", params={"attention": attention}).json()
        assert response["total"] == count == len(expected)
        assert {row["name"] for row in response["items"]} == expected
        web = admin_client.get("/assets", params={"attention": attention})
        assert {row.name for row in web.context["assets"]} == expected
        exported = admin_client.get("/api/v1/export/assets.csv", params={"attention": attention})
        assert "Deleted" not in exported.text and "Ended" not in exported.text
    licenses = admin_client.get("/api/v1/licenses?renewals_due=true").json()
    assert licenses["total"] == stats["license_renewals_within_90_days"] == 2
    assert {row["software_name"] for row in licenses["items"]} == {"Today", "Horizon"}
    web = admin_client.get("/licenses?renewals_due=true")
    assert {row.software_name for row in web.context["licenses"]} == {"Today", "Horizon"}
    exported = admin_client.get("/api/v1/export/licenses.csv?renewals_due=true")
    assert "Cancelled" not in exported.text and "Later" not in exported.text
    dashboard = admin_client.get("/").text
    for link in ("/assets?attention=past_eol", "/assets?attention=expiring", "/licenses?renewals_due=true"):
        assert f'href="{link}"' in dashboard


def test_attention_summary_shows_only_matching_dates(admin_client):
    today = utcnow().date()
    create_asset(admin_client, warranty_expires=str(today),
                 end_of_life_date=str(today + timedelta(days=90)))
    response = admin_client.get("/assets?attention=expiring")
    assert "Warranty or end of life within 90 days" in response.text
    assert "Clear dates" in response.text
    assert "Warranty: " in response.text and "End of life: " in response.text
    create_asset(admin_client, warranty_expires=str(today),
                 end_of_life_date=str(today - timedelta(days=1)))
    past = admin_client.get("/assets?attention=past_eol")
    assert "End of life: " in past.text and "Warranty: " not in past.text


def test_htmx_filters_update_browser_url(admin_client):
    response = admin_client.get("/people?q=A%26B&contract_type=contractor&page=2",
                                headers={"HX-Request": "true"})
    assert response.headers["HX-Push-Url"] == "/people?q=A%26B&contract_type=contractor&page=2"
    response = admin_client.get("/assets?q=Mac&attention=expiring", headers={"HX-Request": "true"})
    assert "attention=expiring" in response.headers["HX-Push-Url"]
    response = admin_client.get("/licenses?q=Slack&renewals_due=true", headers={"HX-Request": "true"})
    assert "renewals_due=true" in response.headers["HX-Push-Url"]


def test_asset_form_offers_only_valid_lifecycle_changes(admin_client):
    def options(response):
        return response.text.split('<select id="status"', 1)[1].split('</select>', 1)[0]
    assert 'value="assigned"' not in options(admin_client.get("/assets/new"))
    asset = create_asset(admin_client)
    person = create_person(admin_client)
    admin_client.post(f"/api/v1/assets/{asset['id']}/assign", json={"person_id": person["id"]})
    select = options(admin_client.get(f"/assets/{asset['id']}/edit"))
    assert 'value="assigned"' in select and 'value="in_repair"' in select
    assert 'value="in_stock"' not in select and 'value="retired"' not in select
