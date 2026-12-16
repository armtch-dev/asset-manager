"""JumpCloud identity decisions, without network access or live connector settings."""

import pytest
from sqlalchemy import select

from app.integrations import ExternalDevice, ExternalUser
from app.models import Asset, Assignment, Category, Person, SyncRun, utcnow
from app.schemas.assets import AssetUpdate
from app.services import assets, sync


def reconcile(db, *, users=(), devices=()):
    run = SyncRun(created_count=0, updated_count=0, skipped_count=0)
    people = sync._PersonMaps(db, "jumpcloud", users)
    inventory = sync._AssetMaps(db, "jumpcloud", devices)
    for user in users:
        sync._upsert_person(db, "jumpcloud", user, run, [], people)
    for device in devices:
        sync._upsert_asset(db, "jumpcloud", device, run, [], inventory, set())
    for device in devices:
        if device.assigned_user_external_id:
            sync._sync_assignment(db, "jumpcloud", device, [], people, inventory)
    db.commit()
    return people, inventory, run


def category(db, name):
    return db.scalar(select(Category.id).where(Category.name == name))


def manual(db, serial, **kwargs):
    asset = Asset(asset_tag=f"TAG-{serial}", name="Local", category_id=category(db, "Desktop"),
                  serial_number=serial, **kwargs)
    db.add(asset)
    db.commit()
    return asset


def test_stable_ids_fill_serial_and_change_email_once(db):
    reconcile(db, users=[ExternalUser("u1", "Ada", "old@example.org")],
              devices=[ExternalDevice("s1")])
    person = db.scalars(select(Person)).one()
    asset = db.scalars(select(Asset)).one()
    users = [ExternalUser("u1", "Ada", "  NEW@EXAMPLE.org "),
             ExternalUser("u2", "Recycled", "OLD@example.org")]
    devices = [ExternalDevice("s1", " Sn-001 ")]
    people, inventory, run = reconcile(db, users=users, devices=devices)
    assert people.by_email == {"new@example.org": person}
    assert people.observed == {"u1"}
    assert (person.email, asset.serial_number) == ("new@example.org", "Sn-001")
    assert inventory.by_serial["sn-001"] is asset
    assert (run.updated_count, run.created_count, run.skipped_count) == (2, 0, 1)
    _, _, repeat = reconcile(db, users=users[:1], devices=devices)
    assert (repeat.updated_count, repeat.skipped_count) == (0, 2)


@pytest.mark.parametrize("email", [" bad email ", "OTHER@example.org", "a" * 255 + "@a.co"])
def test_bad_or_conflicting_email_does_not_refresh_or_authorize_person(db, email):
    holder = Person(source="intune", external_id="i1", email="other@example.org", full_name="I")
    person = Person(source="jumpcloud", external_id="u1", email="old@example.org", full_name="J")
    db.add_all([holder, person])
    db.commit()
    people, _, run = reconcile(db, users=[ExternalUser("u1", "Changed", email)])
    assert not people.observed and run.skipped_count == 1
    assert (person.full_name, person.email, holder.source) == ("J", "old@example.org", "intune")


def test_ambiguous_snapshot_has_no_first_winner(db):
    owner = manual(db, "Ab-123")
    users = [ExternalUser("u1", "One", "a@example.org"), ExternalUser("u2", "Two", "A@example.org")]
    devices = [ExternalDevice("s1", " ab-123 "), ExternalDevice("s2", "AB-123")]
    people, inventory, run = reconcile(db, users=users, devices=devices)
    assert not people.observed and not people.by_email
    assert inventory.blocked_ids == {"s1", "s2"}
    assert owner.source == "manual" and run.skipped_count == 4


def test_serial_placeholders_are_not_keys_or_backfills(db):
    manual(db, "Unknown")
    values = [" Unknown ", "00000000", "To Be Filled By O.E.M.", "Default string", "N/A",
              "System Serial Number", "invalid\nserial", "a" * 101]
    devices = [ExternalDevice(f"s{i}", value) for i, value in enumerate(values)]
    reconcile(db, devices=devices)
    _, inventory, _ = reconcile(db, devices=devices)
    assert len(inventory.by_external_id) == len(values)
    assert all(not a.serial_number for a in inventory.by_external_id.values())


@pytest.mark.parametrize("source", ["intune", "jumpcloud", "deleted", "ambiguous"])
def test_serial_reservations_block_adoption_and_backfill(db, source):
    if source == "deleted":
        owner = manual(db, "Ab-123", deleted_at=utcnow())
    elif source == "ambiguous":
        owner = manual(db, "Ab-123")
        manual(db, "ab-123")
    else:
        owner = manual(db, "Ab-123", source=source, external_id="previous")
    before = (owner.source, owner.external_id)
    for external_id in ("new", "existing"):
        _, inventory, _ = reconcile(db, devices=[ExternalDevice(external_id, " AB-123 ")])
        assert inventory.blocked_ids == {external_id}
        assert (owner.source, owner.external_id) == before
        if external_id == "new":
            assert external_id not in inventory.by_external_id
            reconcile(db, devices=[ExternalDevice("existing")])
        else:
            assert inventory.by_external_id[external_id].serial_number is None


def test_hardware_conflicts_block_refresh_even_after_sparse_snapshot(db):
    first = ExternalDevice("s1", "Sn-123", name="First", raw={"systemInsightsUUID": "abc-123"})
    reconcile(db, devices=[first])
    reconcile(db, devices=[ExternalDevice("s1", raw={"hostname": "host"})])
    for conflict in (ExternalDevice("s1", "Other-1"),
                     ExternalDevice("s1", "sn-123", raw={"systemInsightsUUID": "abc-456"}),
                     ExternalDevice("other", raw={"systemInsightsUUID": "ABC-123"})):
        conflict.name = "Wrong"
        _, inventory, run = reconcile(db, devices=[conflict])
        assert inventory.blocked_ids == {conflict.external_id}
        assert (run.skipped_count, run.updated_count) == (1, 0)
        assert db.scalars(select(Asset)).one().name == "First"


@pytest.mark.parametrize("conflict", ["email", "serial", "uuid"])
def test_conflicting_identity_cannot_authorize_assignment(db, conflict):
    user = ExternalUser("u1", "Ada", "one@example.org")
    device = ExternalDevice("s1", "SN-111", raw={"systemInsightsUUID": "abc-123"})
    reconcile(db, users=[user], devices=[device])
    device.assigned_user_external_id = "u1"
    device.raw["primarySystemUser"] = {"id": "u1"}
    if conflict == "email":
        db.add(Person(email="other@example.org", full_name="Other"))
        user.email = "other@example.org"
    elif conflict == "serial":
        device.serial_number = "SN-222"
    else:
        device.raw["systemInsightsUUID"] = "abc-456"
    reconcile(db, users=[user], devices=[device])
    assert db.scalar(select(Assignment)) is None


def test_manual_adoption_keeps_local_identity_and_category_across_runs(db):
    asset = manual(db, "Ab-123", brand="Local brand", model="Local model")
    device = ExternalDevice("s1", " ab-123 ", name="Remote", brand="Generic", model="Unknown")
    for hint in ("Desktop", "Mobile Phone", "Tablet"):
        device.category_hint = hint
        reconcile(db, devices=[device])
        assert (asset.source, asset.external_id, asset.serial_number) == ("jumpcloud", "s1", "Ab-123")
        assert (asset.name, asset.brand, asset.model) == ("Local", "Local brand", "Local model")
        assert asset.category_id == category(db, "Desktop")
        assert db.scalars(select(Asset)).one() is asset


@pytest.mark.parametrize("bulk", [True, False])
def test_explicit_category_and_refined_model_survive_even_when_hints_coincide(db, bulk):
    device = ExternalDevice("s1", model="MacBook", category_hint="Desktop", name="Old")
    reconcile(db, devices=[device])
    asset = db.scalars(select(Asset)).one()
    laptop = category(db, "Laptop")
    if bulk:
        assets.bulk_update(db, [asset.id], sync._SYSTEM_ACTOR, category_id=laptop)
    else:
        assets.update_asset(db, asset.id, AssetUpdate(category_id=laptop), sync._SYSTEM_ACTOR)
    assets.update_asset(db, asset.id, AssetUpdate(model="Custom M3 Pro"), sync._SYSTEM_ACTOR)
    device.name = "Renamed"
    for hint in ("Mobile Phone", "Laptop", "Tablet"):
        device.category_hint = hint
        reconcile(db, devices=[device])
        assert (asset.category_id, asset.model, asset.name) == (laptop, "Custom M3 Pro", "Renamed")
