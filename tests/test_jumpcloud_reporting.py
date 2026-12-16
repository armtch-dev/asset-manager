import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, inspect, select

from app.models import Integration, SyncRun, User
from app.services.auth import hash_password

SUMMARY = {
    "quality": "partial",
    "users": 12,
    "devices": 7,
    "assignments": 0,
    "warnings": 1,
    "modules": {
        "directory": "complete",
        "insights": "partial",
        "apple_mdm": "unknown",
        "bindings": "complete",
    },
}


def test_summary_migration_preserves_run_history(tmp_path):
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    env = {**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)}

    def migrate(*args):
        subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )

    previous = "6d0f3a8c1e42"
    migrate("upgrade", previous)
    engine = create_engine(url)
    runs = SyncRun.__table__
    with engine.begin() as conn:
        conn.execute(Integration.__table__.insert().values(id=1, name="JC", provider="jumpcloud"))
        conn.execute(runs.insert().values(integration_id=1, status="success", log="Legacy"))
    migrate("upgrade", "head")
    with engine.begin() as conn:
        assert conn.execute(select(runs.c.log, runs.c.summary)).one() == ("Legacy", None)
        conn.execute(runs.update().values(summary=SUMMARY))
        assert conn.scalar(select(runs.c.summary)) == SUMMARY
    migrate("downgrade", previous)
    assert "summary" not in {col["name"] for col in inspect(engine).get_columns("sync_run")}
    with engine.connect() as conn:
        assert conn.execute(select(runs.c.log, runs.c.status)).one() == ("Legacy", "success")
    migrate("upgrade", "head")
    with engine.connect() as conn:
        assert conn.execute(select(runs.c.log, runs.c.summary)).one() == ("Legacy", None)
    engine.dispose()


def test_partial_summary_is_public_but_diagnostics_are_not(db, admin_client, viewer_client):
    feed = Integration(name="JC", provider="jumpcloud")
    run = SyncRun(
        integration=feed,
        status="success",
        created_count=3,
        log="warning: secret-key private@test.local",
        summary={
            **SUMMARY,
            "raw": "private-response",
            "modules": {**SUMMARY["modules"], "debug": "private-response"},
        },
    )
    viewer = User(
        email="reader@test.local", role="viewer", password_hash=hash_password("reader-pass")
    )
    db.add_all([run, viewer])
    db.commit()
    api = f"/api/v1/integrations/{feed.id}/runs"
    poll = f"/integrations/runs/{run.id}/row"
    admin = admin_client.get(api).json()["items"][0]
    assert admin["summary"] == SUMMARY
    assert admin["status"] == "success" and admin["created_count"] == 3
    assert admin["log"] == run.log
    admin_row = admin_client.get(poll).text
    assert run.log in admin_row and "View warnings (1)" in admin_row
    assert "System Insights: incomplete" in admin_row
    assert viewer_client.get(api).json()["items"] == [{**admin, "log": ""}]

    login = viewer_client.post(
        "/login", data={"email": viewer.email, "password": "reader-pass"}, follow_redirects=False
    )
    assert login.status_code == 303
    for path in ("/integrations", poll):
        response = viewer_client.get(path)
        assert response.status_code == 200
        for label in (
            "Success",
            "Quality: partial",
            "Users: 12",
            "Devices: 7",
            "Assignments: 0",
            "Warnings: 1",
        ):
            assert label in response.text
        for private in ("View log", "View warnings", "secret-key", "private@test.local", "private-response"):
            assert private not in response.text


@pytest.mark.parametrize("provider", ["jumpcloud", "intune"])
def test_runs_without_summary_keep_existing_row(db, admin_client, provider):
    run = SyncRun(integration=Integration(name="Legacy", provider=provider), status="success")
    db.add(run)
    db.commit()
    row = admin_client.get(f"/api/v1/integrations/{run.integration_id}/runs").json()["items"][0]
    assert row["summary"] is None
    html = admin_client.get(f"/integrations/runs/{run.id}/row").text
    assert "Success" in html and "Quality:" not in html
