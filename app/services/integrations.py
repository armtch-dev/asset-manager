"""Integration CRUD + connection testing. Secrets are encrypted at rest and
masked in every read path; plaintext settings never leave this module."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import problem
from app.integrations import CONNECTORS, decrypt_settings, encrypt_settings
from app.models import Integration, SyncRun
from app.schemas.integrations import IntegrationCreate, IntegrationRead, IntegrationUpdate
from app.services import sync
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

PROVIDERS = ("jumpcloud", "intune")


def _validate_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        problem(422, f"Unsupported provider {provider!r}. Supported: {', '.join(PROVIDERS)}.")


def _check_unique_name(db: Session, name: str, exclude_id: int | None = None) -> None:
    stmt = select(Integration.id).where(Integration.name == name)
    if exclude_id:
        stmt = stmt.where(Integration.id != exclude_id)
    if db.scalar(stmt) is not None:
        problem(409, f"An integration named {name!r} already exists.")


def _mask_value(value: object) -> str:
    text = str(value)
    if len(text) > 8:
        return "•••" + text[-4:]
    return "•••"


def masked_settings(integration: Integration) -> dict:
    return {
        key: _mask_value(value)
        for key, value in decrypt_settings(integration.settings_encrypted).items()
    }


def to_read(integration: Integration) -> IntegrationRead:
    """Build the API representation; settings values are always masked."""
    read = IntegrationRead.model_validate(integration)
    read.settings = masked_settings(integration)
    return read


def list_integrations(db: Session) -> list[Integration]:
    return list(db.scalars(select(Integration).order_by(Integration.name.asc())))


def get_integration(db: Session, integration_id: int) -> Integration:
    integration = db.get(Integration, integration_id)
    if integration is None:
        problem(404, f"Integration {integration_id} not found.")
    return integration


def create_integration(db: Session, payload: IntegrationCreate, actor: Actor) -> Integration:
    _validate_provider(payload.provider)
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
            "settings": {key: _mask_value(value) for key, value in payload.settings.items()},
        }),
    )
    db.commit()
    return integration


def update_integration(
    db: Session, integration_id: int, payload: IntegrationUpdate, actor: Actor
) -> Integration:
    integration = get_integration(db, integration_id)
    data = payload.model_dump(exclude_unset=True)
    before: dict = {}
    after: dict = {}
    if "settings" in data:
        settings = data.pop("settings") or {}
        before["settings"] = masked_settings(integration)
        integration.settings_encrypted = encrypt_settings(settings)
        after["settings"] = {key: _mask_value(value) for key, value in settings.items()}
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
    integration = get_integration(db, integration_id)
    write_audit(
        db, actor, "delete", "integration", integration.id,
        build_diff({"provider": integration.provider, "name": integration.name}, {}),
    )
    db.delete(integration)  # sync runs cascade via the relationship
    db.commit()


def verify_settings(provider: str, settings: dict) -> tuple[bool, str]:
    """Test plaintext settings (used by POST /integrations?verify=true)."""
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
