import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.integrations import CONNECTORS, decrypt_settings, encrypt_settings
from app.models import Asset, Category, Integration, Person, SyncRun, utcnow
from app.services.jumpcloud_scope import require_single_feed

URL = "/api/v1/integrations"
ORG = "0123456789abcdef01234567"
JC = {"provider": "jumpcloud", "name": "First", "settings": {"api_key": "first-key"}}


@pytest.mark.parametrize("enabled", [True, False])
def test_only_one_jumpcloud_including_disabled(admin_client, enabled):
    assert admin_client.post(URL, json={**JC, "enabled": enabled}).status_code == 201
    other = {**JC, "name": "Second", "enabled": not enabled}
    assert admin_client.post(URL, json=other).status_code == 409
    for name in ("A", "B"):
        assert admin_client.post(URL, json={"provider": "intune", "name": name}).status_code == 201


def test_legacy_duplicate_blocks_edits_and_recheck(db, admin_client):
    first = Integration(provider="jumpcloud", name="First")
    db.add(first)
    db.commit()
    require_single_feed(db, first)
    other = Integration(provider="jumpcloud", name="Second", enabled=False)
    db.add(other)
    db.commit()
    for feed in (first, other):
        with pytest.raises(HTTPException) as error:
            require_single_feed(db, feed)
        assert error.value.status_code == 409
        assert admin_client.patch(f"{URL}/{feed.id}", json={"enabled": True}).status_code == 409


@pytest.mark.parametrize("org", [None, ORG])
def test_rotate_key_without_changing_scope(db, admin_client, org):
    scope = {"org_id": org} if org else {}
    created = admin_client.post(URL, json={**JC, "settings": {**JC["settings"], **scope}})
    url = f"{URL}/{created.json()['id']}"
    rotated = {"api_key": "rotated-key", "region": "us", **scope}
    response = admin_client.patch(url, json={"settings": rotated})
    assert response.status_code == 200
    assert "rotated-key" not in response.text
    for change in ({"org_id": "a" * 24}, {"region": "eu"}, {} if org else {"org_id": ORG}):
        settings = {"api_key": "other-key", **change}
        assert admin_client.patch(url, json={"settings": settings}).status_code in (409, 422)
    assert decrypt_settings(db.scalar(select(Integration.settings_encrypted))) == rotated


@pytest.mark.parametrize("invalid", [
    {"region": "eu"}, {"base_url": "https://example.invalid"}, {"org_id": ""},
    {"org_id": ORG + "\n"}, {"org_id": "x" * 24}, {"org_id": 123}, {"org_id": None},
])
def test_invalid_scope_rejected_before_verification_and_save(admin_client, monkeypatch, invalid):
    monkeypatch.setattr(CONNECTORS["jumpcloud"], "test_connection", lambda _: pytest.fail("called"))
    payload = {**JC, "settings": {**JC["settings"], **invalid}}
    for url in (URL, URL + "?verify=true"):
        response = admin_client.post(url, json=payload)
        assert response.status_code == 422
        assert "first-key" not in response.text


@pytest.mark.parametrize("kind", ["deleted_asset", "inactive_person"])
def test_orphaned_inventory_blocks_reconnect(db, admin_client, kind):
    created = admin_client.post(URL, json=JC)
    if kind == "deleted_asset":
        row = Asset(asset_tag="JC-1", name="Mac", category_id=db.scalar(select(Category.id)),
                    deleted_at=utcnow(), source="jumpcloud", external_id="1")
    else:
        row = Person(full_name="Test", email="test@example.org", is_active=False,
                     source="jumpcloud", external_id="1")
    db.add(row)
    db.commit()
    assert admin_client.delete(f"{URL}/{created.json()['id']}").status_code == 204
    assert admin_client.post(URL, json=JC).status_code == 409


def test_cannot_delete_with_running_sync(db, admin_client):
    feed_id = admin_client.post(URL, json=JC).json()["id"]
    run = SyncRun(integration_id=feed_id)
    db.add(run)
    db.commit()
    assert admin_client.delete(f"{URL}/{feed_id}").status_code == 409
    db.refresh(run)
    assert run.status == "running"
    run.status = "success"
    db.commit()
    assert admin_client.delete(f"{URL}/{feed_id}").status_code == 204


def test_legacy_invalid_configuration_can_be_disabled_and_corrected(db, admin_client):
    feed = Integration(provider="jumpcloud", name="Old", settings_encrypted=encrypt_settings(
        {"api_key": "old", "unused": "ignored"}
    ))
    db.add(feed)
    db.commit()
    url = f"{URL}/{feed.id}"
    assert admin_client.patch(url, json={"enabled": False}).status_code == 200
    assert admin_client.patch(url, json={"settings": {"api_key": "old"}}).status_code == 200
    assert admin_client.patch(url, json={"enabled": True}).status_code == 200


def test_unscoped_key_cannot_replace_people_only_feed(db, admin_client):
    feed = admin_client.post(URL, json=JC).json()
    db.add(Person(full_name="One", email="one@example.com", source="jumpcloud", external_id="u1"))
    db.commit()
    response = admin_client.patch(f"{URL}/{feed['id']}", json={"settings": {"api_key": "other"}})
    assert response.status_code == 409
    assert decrypt_settings(db.scalar(select(Integration.settings_encrypted))) == JC["settings"]


@pytest.mark.parametrize("discovery", [
    {"results": [], "totalCount": 0},
    {"results": [{"_id": ORG}], "totalCount": 2},
    {"results": [{"_id": "bad"}], "totalCount": 1},
])
def test_ambiguous_org_is_not_pinned(db, admin_client, monkeypatch, discovery):
    feed = admin_client.post(URL, json=JC).json()
    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=discovery)
    )) as client:
        monkeypatch.setattr(CONNECTORS["jumpcloud"], "client", client)
        response = admin_client.post(f"{URL}/{feed['id']}/verify-organization")
    assert response.status_code == 409
    assert decrypt_settings(db.scalar(select(Integration.settings_encrypted))) == JC["settings"]


def test_deleting_one_ambiguous_feed_cannot_transfer_inventory(db, admin_client):
    feeds = [Integration(provider="jumpcloud", name=name) for name in ("A", "B")]
    db.add_all(feeds)
    db.add(Person(full_name="One", email="one@example.com", source="jumpcloud", external_id="u1"))
    db.commit()
    for feed in feeds:
        assert admin_client.delete(f"{URL}/{feed.id}").status_code == 409
        assert admin_client.patch(f"{URL}/{feed.id}", json={"enabled": False}).status_code == 200


def test_pin_before_rotation_and_reject_wrong_org(db, admin_client, viewer_client, monkeypatch):
    feed = admin_client.post(URL, json=JC).json()
    url = f"{URL}/{feed['id']}"
    db.add(Person(full_name="One", email="one@example.com", source="jumpcloud", external_id="u1"))
    db.commit()
    assert viewer_client.post(url + "/verify-organization").status_code == 403

    def reply(request):
        assert request.method == "GET" and request.url.params["fields"] == "_id"
        key = request.headers["x-api-key"]
        if key == "first-key":
            assert request.url.path == "/api/organizations" and "x-org-id" not in request.headers
            return httpx.Response(200, json={"results": [{"_id": ORG}], "totalCount": 1})
        assert request.url.path == f"/api/organizations/{ORG}"
        assert request.headers["x-org-id"] == ORG
        return httpx.Response(200, json={"_id": ORG if key == "same" else "f" * 24})

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(CONNECTORS["jumpcloud"], "client", client)
        assert admin_client.post(url + "/verify-organization").status_code == 200
        for key, status in [("wrong", 409), ("same", 200)]:
            data = {"settings": {"api_key": key, "org_id": ORG}}
            assert admin_client.patch(url, json=data).status_code == status
            saved = decrypt_settings(db.scalar(select(Integration.settings_encrypted)))
            assert saved["api_key"] == ("first-key" if key == "wrong" else "same")


def test_recheck_reads_current_database_settings(db, admin_client):
    feed = Integration(provider="jumpcloud", name="First",
                       settings_encrypted=encrypt_settings({"region": "eu"}))
    db.add(feed)
    db.commit()
    with pytest.raises(HTTPException):
        require_single_feed(db, feed)
    feed.settings_encrypted = encrypt_settings(JC["settings"])
    db.commit()
    require_single_feed(db, feed)
    response = admin_client.patch(f"{URL}/{feed.id}", json={"settings": {"api_key": "new"}})
    assert response.status_code == 200
    with pytest.raises(HTTPException) as error:
        require_single_feed(db, feed)
    assert error.value.status_code == 409
