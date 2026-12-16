import os
import subprocess
import sys

import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import build_engine
from app.models import AuditLog, Integration, RegisterDecision


def _decision(**changes):
    values = {
        "integration_id": 1, "organization_id": "org-a", "resource_kind": "device",
        "external_id": "shared", "field": "name", "action": "accepted", "fingerprint": "a" * 64,
    }
    return RegisterDecision(**(values | changes))


def _check_decisions(db):
    first = _decision(target_id=999)
    db.add_all([
        first, _decision(integration_id=2, action="ignored"),
        _decision(organization_id="org-b", action="rejected"),
        _decision(resource_kind="accessory", action="pinned"),
        _decision(resource_kind="location", action="reset"),
        _decision(external_id="another", action="linked"),
        _decision(field="owner", action="unlinked"),
        _decision(field="stock", action="imported"),
    ])
    db.commit()
    assert first.revision == 1 and first.target_id == 999
    assert first.created_at and first.updated_at
    for invalid in [
        _decision(action="ignored", fingerprint="b" * 64, revision=2),
        _decision(integration_id=99), _decision(resource_kind="devices"),
        _decision(field="other", action="unknown"), _decision(field="other", fingerprint="short"),
    ]:
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(invalid)
            db.flush()
    db.delete(db.get(Integration, 1))
    db.commit()
    assert db.scalars(select(RegisterDecision.integration_id)).all() == [2]


def _seed(db):
    db.add_all([
        Integration(id=1, name="First", provider="jumpcloud"),
        Integration(id=2, name="Second", provider="jumpcloud"),
    ])
    db.commit()


def test_register_decision_model(db):
    _seed(db)
    _check_decisions(db)


def test_register_decision_migration(tmp_path):
    previous = "ab314fc09d52"
    url = f"sqlite:///{tmp_path / 'decisions.db'}"

    def migrate(direction, revision):
        subprocess.run(
            [sys.executable, "-m", "alembic", direction, revision],
            env={**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)},
            check=True, timeout=30,
        )

    migrate("upgrade", previous)
    engine = build_engine(url)
    with Session(engine) as db:
        _seed(db)
        db.add(AuditLog(
            actor="admin", action="review", entity_type="integration", entity_id=2,
            diff={"reason": "verified"},
        ))
        db.commit()
    migrate("upgrade", "head")
    with Session(engine) as db:
        assert db.scalar(select(RegisterDecision.id)) is None
        _check_decisions(db)
    migrate("downgrade", previous)
    assert not inspect(engine).has_table("register_decision")
    migrate("upgrade", "head")
    with Session(engine) as db:
        assert db.scalar(select(RegisterDecision.id)) is None
        assert db.get(Integration, 2).name == "Second"
        assert db.scalar(select(AuditLog.diff)) == {"reason": "verified"}
    engine.dispose()
