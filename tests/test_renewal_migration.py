import os
import subprocess
import sys
from datetime import date

from sqlalchemy import create_engine, select

from app.models import License, LicenseRenewalReminder, Webhook, WebhookDelivery


def test_renewal_migration_preserves_existing_cycles(tmp_path):
    url = f"sqlite:///{tmp_path / 'renewals.db'}"
    env = {**os.environ, "DATABASE_URL": url, "DATA_DIR": str(tmp_path)}

    def migrate(*args):
        subprocess.run([sys.executable, "-m", "alembic", *args], env=env,
                       capture_output=True, text=True, timeout=30, check=True)

    migrate("upgrade", "5c9e2f7b0d31")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(License.__table__.insert().values(id=1, software_name="Annual"))
        conn.execute(Webhook.__table__.insert().values(id=1, name="Hook", url="https://local"))
        for renewal_date in ("2026-09-30", "2026-09-30", "2027-09-30"):
            conn.execute(WebhookDelivery.__table__.insert().values(
                webhook_id=1, event="license.renewal_due", status="success",
                payload={"data": {"license_id": 1, "renewal_date": renewal_date,
                                  "threshold_days": 30}},
            ))
    migrate("upgrade", "head")
    with engine.begin() as conn:
        conn.execute(WebhookDelivery.__table__.delete())
        assert set(conn.execute(select(LicenseRenewalReminder.__table__)).tuples()) == {
            (1, date(2026, 9, 30), 30), (1, date(2027, 9, 30), 30),
        }
    migrate("downgrade", "5c9e2f7b0d31")
    migrate("upgrade", "head")
    engine.dispose()
