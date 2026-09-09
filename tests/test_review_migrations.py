import os
import subprocess
import sys
from datetime import UTC, datetime

from sqlalchemy import create_engine, inspect, select

from app.models import Asset, Assignment, Category, Person


def test_review_migrations_preserve_history_and_reject_ambiguous_ownership(tmp_path):
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    env = {**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)}

    def migrate(*args):
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args], env=env,
            capture_output=True, text=True, timeout=30, check=False,
        )

    result = migrate("upgrade", "3a9f2c4d8b1e")
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(Category.__table__.insert().values(id=1, name="Laptop"))
        conn.execute(Person.__table__.insert().values(id=1, full_name="Ada", email="ada@test.local"))
        conn.execute(Asset.__table__.insert().values(id=1, asset_tag="A1", name="Laptop", category_id=1))
        conn.execute(Assignment.__table__.insert().values(id=1, asset_id=1, person_id=1))
        conn.execute(Assignment.__table__.insert().values(id=2, asset_id=1, person_id=1))
    result = migrate("upgrade", "head")
    assert result.returncode != 0
    assert "Multiple open assignments for asset IDs [1]" in result.stderr
    with engine.begin() as conn:
        assert conn.execute(select(Assignment.id)).scalars().all() == [1, 2]
        conn.execute(Assignment.__table__.update().where(Assignment.id == 1).values(
            returned_at=datetime(2026, 9, 9, tzinfo=UTC)
        ))
    result = migrate("upgrade", "head")
    assert result.returncode == 0, result.stderr
    assert "totp_attempts" in {col["name"] for col in inspect(engine).get_columns("user")}
    assert "uq_assignment_open_asset" in {idx["name"] for idx in inspect(engine).get_indexes("assignment")}
    result = migrate("downgrade", "3a9f2c4d8b1e")
    assert result.returncode == 0, result.stderr
    with engine.connect() as conn:
        assert len(conn.execute(select(Assignment.id)).all()) == 2
    result = migrate("upgrade", "head")
    assert result.returncode == 0, result.stderr
    engine.dispose()
