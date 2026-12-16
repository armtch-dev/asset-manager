"""Integration CRUD + connection testing. Secrets are encrypted at rest and
masked in every read path; plaintext settings never leave this module."""

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.errors import problem
from app.integrations import CONNECTORS, decrypt_settings, encrypt_settings
from app.models import Integration, SyncRun
from app.schemas.integrations import IntegrationCreate, IntegrationRead, IntegrationUpdate
from app.services import fleet, jumpcloud_scope, sync
from app.services.audit import build_diff, mask_value, write_audit
from app.services.auth import Actor
from app.services.lookups import check_unique_name

PROVIDERS = ("jumpcloud", "intune")


def _validate_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        problem(422, f"Unsupported provider {provider!r}. Supported: {', '.join(PROVIDERS)}.")


def _check_unique_name(db: Session, name: str, exclude_id: int | None = None) -> None:
    check_unique_name(db, Integration, name, "integration", exclude_id=exclude_id)


def masked_settings(integration: Integration) -> dict:
    return {
        key: value if (
            key in ("assets_preview", "assets_approvals", *jumpcloud_scope.FLEET_FLAGS, *jumpcloud_scope.SOFTWARE_FLAGS)
            and isinstance(value, bool)
        ) or (key in jumpcloud_scope.FLEET_LIMITS and type(value) is int) else mask_value(value)
        for key, value in decrypt_settings(integration.settings_encrypted).items()
    }


def to_read(integration: Integration) -> IntegrationRead:
    """Build the API representation; settings values are always masked."""
    read = IntegrationRead.model_validate(integration)
    read.settings = masked_settings(integration)
    return read


def local_approvals_enabled(db: Session) -> bool:
    feeds = db.scalars(select(Integration).where(Integration.provider == "jumpcloud")).all()
    return len(feeds) == 1 and masked_settings(feeds[0]).get("assets_approvals") is True


def software_feed(db: Session) -> int | None:
    for feed in db.scalars(select(Integration).where(Integration.provider == "jumpcloud")):
        flags = masked_settings(feed)
        if any(flags.get(flag) is True for flag in jumpcloud_scope.SOFTWARE_FLAGS):
            return feed.id
    return None


def list_integrations(db: Session) -> list[Integration]:
    return list(db.scalars(select(Integration).order_by(Integration.name.asc())))


def get_integration(db: Session, integration_id: int) -> Integration:
    integration = db.get(Integration, integration_id)
    if integration is None:
        problem(404, f"Integration {integration_id} not found.")
    return integration


def _lock_integration_writes(db: Session) -> None:
    # Serialize first-feed creation even when there is no row to lock yet.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("UPDATE integration SET id = id WHERE 0"))  # acquire the writer lock
    else:
        db.execute(text("LOCK TABLE integration IN SHARE ROW EXCLUSIVE MODE"))


def create_integration(db: Session, payload: IntegrationCreate, actor: Actor) -> Integration:
    _validate_provider(payload.provider)
    if payload.provider == "jumpcloud":
        jumpcloud_scope.validate_settings(payload.settings)
        _lock_integration_writes(db)
        jumpcloud_scope.require_new_feed(db)
    _check_unique_name(db, payload.name)
    integration = Integration(
        provider=payload.provider,
        name=payload.name,
        enabled=payload.enabled,
        sync_interval_minutes=payload.sync_interval_minutes,
        settings_encrypted=encrypt_settings(payload.settings),
    )
    db.add(integration)
    db.flush()
    write_audit(
        db, actor, "create", "integration", integration.id,
        build_diff({}, {
            "provider": payload.provider,
            "name": payload.name,
            "enabled": payload.enabled,
            "sync_interval_minutes": payload.sync_interval_minutes,
            "settings": {key: mask_value(value) for key, value in payload.settings.items()},
        }),
    )
    db.commit()
    return integration


def verify_jumpcloud_org(db: Session, integration_id: int, actor: Actor) -> Integration:
    """Pin a legacy feed while its original key is still valid."""
    integration = get_integration(db, integration_id)
    if integration.provider != "jumpcloud":
        problem(422, "Only JumpCloud integrations support organization verification.")
    jumpcloud_scope.require_single_feed(db, integration)
    settings = decrypt_settings(integration.settings_encrypted)
    org = CONNECTORS["jumpcloud"].organization_id(settings)
    if not org or (settings.get("org_id") and settings["org_id"].lower() != org):
        problem(409, "Could not verify one JumpCloud organization. Check the current key and access.")
    if not settings.get("org_id"):
        _lock_integration_writes(db)
        jumpcloud_scope.require_single_feed(db, integration)
        settings["org_id"] = org
        integration.settings_encrypted = encrypt_settings(settings)
        write_audit(db, actor, "update", "integration", integration.id,
                    build_diff({}, {"org_id": mask_value(org)}))
        db.commit()
    return integration


def update_integration(
    db: Session, integration_id: int, payload: IntegrationUpdate, actor: Actor
) -> Integration:
    integration = get_integration(db, integration_id)
    data = payload.model_dump(exclude_unset=True)
    if integration.provider == "jumpcloud":
        original = integration.settings_encrypted
        verified = False
        if "settings" in data:
            settings = data["settings"] or {}
            jumpcloud_scope.validate_settings(settings)
            current = decrypt_settings(original)
            org = current.get("org_id")
            if org != settings.get("org_id"):
                problem(409, "Cannot change the JumpCloud organization without inventory review.")
            rotating = current.get("api_key") != settings.get("api_key")
            if rotating and org and jumpcloud_scope.has_inventory(db):
                # Perform the network read before acquiring any database write lock.
                if CONNECTORS["jumpcloud"].organization_id(settings) != org.lower():
                    problem(409, "The new key could not verify the saved JumpCloud organization.")
                verified = True
        # Even a quarantined legacy configuration must be safe to switch off.
        if db.get_bind().dialect.name == "sqlite":
            _lock_integration_writes(db)
        db.refresh(integration, with_for_update=True)
        if integration.settings_encrypted != original:
            problem(409, "Integration settings changed. Reload before saving.")
        if "settings" in data and rotating and not verified and jumpcloud_scope.has_inventory(db):
            problem(409, "Verify the JumpCloud organization before rotating the key.")
        if data.get("enabled") is not False or "settings" in data:
            jumpcloud_scope.require_single_feed(db, integration, replacing="settings" in data)
    before: dict = {}
    after: dict = {}
    if "settings" in data:
        settings = data.pop("settings") or {}
        before["settings"] = masked_settings(integration)
        if integration.provider == "jumpcloud" and any(
            current.get(key) and not settings.get(key) for key in jumpcloud_scope.FLEET_FLAGS
        ):
            fleet.clear_disabled(db, settings)
        integration.settings_encrypted = encrypt_settings(settings)
        after["settings"] = masked_settings(integration)
    if "name" in data:
        _check_unique_name(db, data["name"], exclude_id=integration.id)
    for key, value in data.items():
        before[key] = getattr(integration, key)
        after[key] = value
        setattr(integration, key, value)
    diff = build_diff(before, after)
    if diff["after"]:
        write_audit(db, actor, "update", "integration", integration.id, diff)
    db.commit()
    return integration


def delete_integration(db: Session, integration_id: int, actor: Actor) -> None:
    if db.get_bind().dialect.name == "sqlite":
        _lock_integration_writes(db)
    integration = get_integration(db, integration_id)
    # On Postgres the parent row lock also blocks a concurrent run's FK insert.
    db.refresh(integration, with_for_update=True)
    if integration.provider == "jumpcloud" and jumpcloud_scope.has_inventory(db):
        # Removing one ambiguous feed must not implicitly give the other all inventory.
        jumpcloud_scope.require_single_feed(db, integration, replacing=True)
    if db.scalar(select(SyncRun.id).where(
        SyncRun.integration_id == integration_id, SyncRun.status == "running"
    )) is not None:
        problem(409, "Cannot delete an integration while a sync is running.")
    write_audit(
        db, actor, "delete", "integration", integration.id,
        build_diff({"provider": integration.provider, "name": integration.name}, {}),
    )
    if integration.provider == "jumpcloud":
        fleet.clear_disabled(db, {})
    db.delete(integration)  # sync runs cascade via the relationship
    db.commit()


def verify_settings(provider: str, settings: dict) -> tuple[bool, str]:
    """Test plaintext settings (used by POST /integrations?verify=true)."""
    if provider == "jumpcloud":
        jumpcloud_scope.validate_settings(settings)
    connector = CONNECTORS.get(provider)
    if connector is None:
        return False, f"No connector registered for provider {provider!r}."
    return connector.test_connection(settings)


def test_connection(integration: Integration) -> tuple[bool, str]:
    return verify_settings(
        integration.provider, decrypt_settings(integration.settings_encrypted)
    )


def trigger_sync(db: Session, integration: Integration) -> SyncRun:
    """Run a sync synchronously (the API layer defers via BackgroundTasks instead)."""
    return sync.run_sync(db, integration)


def list_runs(
    db: Session, integration_id: int, *, page: int = 1, per_page: int = 50
) -> tuple[list[SyncRun], int]:
    get_integration(db, integration_id)  # 404 when the integration is unknown
    stmt = select(SyncRun).where(SyncRun.integration_id == integration_id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    stmt = stmt.order_by(SyncRun.id.desc()).offset((page - 1) * per_page).limit(per_page)
    return list(db.scalars(stmt).all()), total
