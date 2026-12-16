import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import build_engine
from app.models import Asset, Category, Integration, Location, Person, SourceLink, as_utc, utcnow
from app.services import sync


def _seed(db):
    db.add_all([
        Integration(id=1, name="First", provider="jumpcloud", enabled=False),
        Asset(id=1, name="Laptop", category=Category(name="Test computers"), asset_tag="A1",
              serial_number="ABC", source="jumpcloud", external_id="legacy-system"),
        Asset(id=2, name="Desktop", category=Category(name="Test desktops"), asset_tag="A2"),
        Person(id=1, full_name="Ada", email="ada@example.org", source="jumpcloud",
               external_id="legacy-user"),
        Location(id=1, name="Office"),
    ])
    db.commit()


def _link(kind, **fields):
    defaults = {"integration_id": 1, "organization_id": "org-a", "external_id": "shared"}
    return SourceLink(resource_kind=kind, **(defaults | fields))


def test_concurrent_organizations_and_multiple_ids_per_device(db, engine):
    _seed(db)
    barrier = Barrier(2, timeout=10)

    def write(org, asset_id):
        with Session(engine) as session:
            session.add(_link("system", organization_id=org, asset_id=asset_id))
            barrier.wait()
            session.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, ["org-a", "org-b"], [1, 2]))
    assert set(db.execute(select(SourceLink.organization_id, SourceLink.asset_id))) == {
        ("org-a", 1), ("org-b", 2),
    }
    db.add(Integration(id=2, name="Second", provider="jumpcloud", enabled=False))
    db.flush()
    db.add_all([_link("system", integration_id=2, asset_id=2),
                _link("system", external_id="another", asset_id=1)])
    db.commit()
    with pytest.raises(IntegrityError):
        db.add(_link("system", asset_id=2))
        db.flush()
    db.rollback()
    assert db.get(Asset, 1).external_id == "legacy-system"
    assert db.get(Asset, 2).external_id is None


def _check_link_contract(db):
    for invalid in [
        _link("system"), _link("device", asset_id=1, person_id=1),
        _link("accessory", location_id=1), _link("system", person_id=1),
        _link("user", asset_id=1), _link("location", person_id=1),
        _link("unknown", asset_id=1), _link("system", asset_id=1, organization_id=" "),
        _link("system", asset_id=1, external_id=""),
        _link("system", asset_id=1, integration_id=99), _link("system", asset_id=99),
        _link("user", person_id=99), _link("location", location_id=99),
    ]:
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(invalid)
            db.flush()
    seen = utcnow()
    db.add_all([
        _link("system", asset_id=1, last_seen_at=seen), _link("device", asset_id=1),
        _link("accessory", asset_id=2), _link("user", person_id=1), _link("location", location_id=1),
    ])
    db.commit()
    assert as_utc(db.scalar(select(SourceLink.last_seen_at).filter_by(resource_kind="system"))) == seen
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(_link("system", asset_id=2))
        db.flush()


def test_typed_links_and_integration_removal(db):
    _seed(db)
    _check_link_contract(db)
    # Even populated links must not change provider-only reconciliation before approval.
    assert sync._AssetMaps(db, "jumpcloud").by_external_id == {"legacy-system": db.get(Asset, 1)}
    assert sync._PersonMaps(db, "jumpcloud").by_external_id == {"legacy-user": db.get(Person, 1)}
    db.delete(db.get(Integration, 1))
    db.commit()
    db.expire_all()
    assert db.scalar(select(SourceLink.id)) is None
    assert db.get(Asset, 1).serial_number == "ABC"
    assert db.get(Asset, 2).asset_tag == "A2"
    assert db.get(Person, 1).email == "ada@example.org"
    assert db.get(Location, 1).name == "Office"


def test_fresh_and_populated_migration_without_legacy_backfill(tmp_path):
    previous = "7c93f2a41b08"
    url = f"sqlite:///{tmp_path / 'links.db'}"

    def migrate(direction, revision):
        subprocess.run(
            [sys.executable, "-m", "alembic", direction, revision],
            env={**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)},
            capture_output=True, text=True, timeout=30, check=True,
        )

    migrate("upgrade", "head")
    engine = build_engine(url)
    schema = inspect(engine)
    assert {tuple(index["column_names"]) for index in schema.get_indexes("source_link")} >= {
        ("asset_id",), ("person_id",), ("location_id",),
    }
    migrate("downgrade", previous)
    with Session(engine) as db:
        _seed(db)
    migrate("upgrade", "head")
    for table, key in [("asset", "serial_number"), ("person", "email")]:
        constraints = inspect(engine).get_unique_constraints(table)
        assert {tuple(c["column_names"]) for c in constraints} >= {("source", "external_id"), (key,)}
    with Session(engine) as db:
        assert db.scalar(select(SourceLink.id)) is None
        _check_link_contract(db)
    migrate("downgrade", previous)
    assert not inspect(engine).has_table("source_link")
    with Session(engine) as db:
        assert db.execute(select(Asset.external_id, Asset.serial_number).filter_by(id=1)).one() == (
            "legacy-system", "ABC",
        )
        assert db.execute(select(Person.external_id, Person.email)).one() == (
            "legacy-user", "ada@example.org",
        )
        assert db.get(Integration, 1).name == "First"
        assert db.get(Location, 1).name == "Office"
    migrate("upgrade", "head")
    with Session(engine) as db:
        assert db.scalar(select(SourceLink.id)) is None
    engine.dispose()
