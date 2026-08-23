"""v1.3: hardening indexes

Partial unique index (one running sync run per integration) plus the query
indexes for the filter columns the v1.3 hardening added to the models.

Revision ID: 3a9f2c4d8b1e
Revises: 2eb1f3f7990b
Create Date: 2026-08-22 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = '3a9f2c4d8b1e'
down_revision = '2eb1f3f7990b'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # One running sync run per integration (see app/models/ops.SyncRun).
    op.create_index(
        'uq_sync_run_running_integration',
        'sync_run',
        ['integration_id'],
        unique=True,
        sqlite_where=sa.text("status = 'running'"),
        postgresql_where=sa.text("status = 'running'"),
    )

    # Asset filter columns (list view filters + dashboard BETWEEN scans).
    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_asset_vendor_id'), ['vendor_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_asset_condition'), ['condition'], unique=False)
        batch_op.create_index(
            batch_op.f('ix_asset_warranty_expires'), ['warranty_expires'], unique=False
        )
        batch_op.create_index(
            batch_op.f('ix_asset_end_of_life_date'), ['end_of_life_date'], unique=False
        )

    # License filter columns (list view filters + daily renewal scan).
    with op.batch_alter_table('license', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_license_company_id'), ['company_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_license_billing_cycle'), ['billing_cycle'], unique=False)
        batch_op.create_index(
            batch_op.f('ix_license_renewal_date'), ['renewal_date'], unique=False
        )
        batch_op.create_index(batch_op.f('ix_license_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_license_deleted_at'), ['deleted_at'], unique=False)

    # Person filter columns (list view filters + the assign dropdown's
    # is_active filter, which runs on every assets page render).
    with op.batch_alter_table('person', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_person_contract_type'), ['contract_type'], unique=False
        )
        batch_op.create_index(batch_op.f('ix_person_department'), ['department'], unique=False)
        batch_op.create_index(batch_op.f('ix_person_location_id'), ['location_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_person_is_active'), ['is_active'], unique=False)

    # The daily renewal-reminder dedupe scans deliveries by event.
    with op.batch_alter_table('webhook_delivery', schema=None) as batch_op:
        batch_op.create_index('ix_webhook_delivery_event', ['event'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('webhook_delivery', schema=None) as batch_op:
        batch_op.drop_index('ix_webhook_delivery_event')

    with op.batch_alter_table('person', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_person_is_active'))
        batch_op.drop_index(batch_op.f('ix_person_location_id'))
        batch_op.drop_index(batch_op.f('ix_person_department'))
        batch_op.drop_index(batch_op.f('ix_person_contract_type'))

    with op.batch_alter_table('license', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_license_deleted_at'))
        batch_op.drop_index(batch_op.f('ix_license_status'))
        batch_op.drop_index(batch_op.f('ix_license_renewal_date'))
        batch_op.drop_index(batch_op.f('ix_license_billing_cycle'))
        batch_op.drop_index(batch_op.f('ix_license_company_id'))

    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_asset_end_of_life_date'))
        batch_op.drop_index(batch_op.f('ix_asset_warranty_expires'))
        batch_op.drop_index(batch_op.f('ix_asset_condition'))
        batch_op.drop_index(batch_op.f('ix_asset_vendor_id'))

    op.drop_index('uq_sync_run_running_integration', table_name='sync_run')
