import os
import subprocess
import sys

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import build_engine
from app.models import Asset, Category, IdentityConflict, Integration


def _seed(db):
    db.add_all(
        [
            Integration(id=1, name="First", provider="jumpcloud"),
            Integration(id=2, name="Second", provider="jumpcloud"),
            Asset(id=1, asset_tag="A1", name="Laptop", category=Category(name="Test laptop")),
        ]
    )
    db.commit()


def _check_conflicts(db):
    values = {
        "integration_id": 1,
        "group_key": "a" * 64,
        "fingerprint": "b" * 64,
        "candidates": [{"id": "first"}, {"id": "second"}],
        "reasons": ["shared serial"],
    }
    conflict = IdentityConflict(**values)
    db.add_all([conflict, IdentityConflict(**(values | {"integration_id": 2}))])
    db.commit()
    db.refresh(conflict)
    assert conflict.created_at and conflict.updated_at
    assert (conflict.state, conflict.revision) == ("open", 1)
    assert conflict.asset_id is None and conflict.primary_id is None
    assert conflict.candidates == values["candidates"] and conflict.reasons == values["reasons"]

    for changes in [
        {"fingerprint": "c" * 64},
        {"integration_id": 99},
        {"group_key": "d" * 64, "asset_id": 99},
        {"group_key": "e" * 64, "state": "invalid"},
    ]:
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(IdentityConflict(**(values | changes)))
            db.flush()

    conflict.asset_id = 1
    conflict.primary_id = "first"
    for state in ("primary", "separate", "closed"):
        conflict.state = state
        db.flush()
    db.delete(db.get(Integration, 1))
    db.commit()
    assert db.scalars(select(IdentityConflict.integration_id)).all() == [2]


def test_identity_conflict_model(db):
    _seed(db)
    _check_conflicts(db)


def test_identity_conflict_migration(tmp_path):
    previous = "a14590ed8f21"
    url = f"sqlite:///{tmp_path / 'identity.db'}"

    def migrate(direction, revision):
        subprocess.run(
            [sys.executable, "-m", "alembic", direction, revision],
            env={**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)},
            check=True,
            timeout=30,
        )

    migrate("upgrade", previous)
    engine = build_engine(url)
    with Session(engine) as db:
        _seed(db)
    migrate("upgrade", "b63e90cf6a42")
    with Session(engine) as db:
        assert db.scalar(select(IdentityConflict.id)) is None
        _check_conflicts(db)
    migrate("downgrade", previous)
    assert not inspect(engine).has_table("identity_conflict")
    migrate("upgrade", "b63e90cf6a42")
    with Session(engine) as db:
        assert db.scalar(select(IdentityConflict.id)) is None
        assert db.get(Integration, 2).name == "Second"
        assert db.get(Asset, 1).asset_tag == "A1"
    engine.dispose()
