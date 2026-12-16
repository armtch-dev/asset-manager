"""Guard provider-only inventory until links are scoped by integration and org."""

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.errors import problem
from app.integrations import decrypt_settings
from app.models import Asset, Integration, Person, SourceLink

SOFTWARE_FLAGS = ("software_inventory", "saas_discovery", "saas_finance")
FLEET_FLAGS = ("fleet_hardware", "fleet_apple", "fleet_security")
FLEET_LIMITS = {"fleet_interval_hours": (24, 1, 168), "fleet_request_limit": (100, 1, 1000)}


def require_key(settings: dict) -> None:
    key = settings.get("api_key")
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or " " in key:
        problem(422, "Enter a valid JumpCloud API key.")


def validate_settings(settings: dict) -> None:
    if settings.keys() - {"api_key", "region", "assets_preview", "assets_approvals",
                          *FLEET_FLAGS, *FLEET_LIMITS, *SOFTWARE_FLAGS, "software_titles"}:
        problem(422, "Unsupported JumpCloud setting.")
    for flag in (*FLEET_FLAGS, *SOFTWARE_FLAGS):
        if not isinstance(settings.get(flag, False), bool):
            problem(422, f"{flag} must be a boolean.")
    for key, (default, low, high) in FLEET_LIMITS.items():
        value = settings.get(key, default)
        if type(value) is not int or not low <= value <= high:
            problem(422, f"{key} must be an integer from {low} to {high}.")
    titles = settings.get("software_titles", [])
    if not isinstance(titles, list) or len(titles) > 50 or any(
        not isinstance(title, str) or not title.isprintable() or not 1 <= len(title.strip()) <= 150
        for title in titles
    ):
        problem(422, "List up to 50 software titles, each 1–150 characters.")
    if settings.get("software_inventory") and not titles:
        problem(422, "Enter at least one software title to collect.")
    if settings.get("saas_finance") and not settings.get("saas_discovery"):
        problem(422, "Contract review requires SaaS discovery.")
    if not isinstance(settings.get("assets_preview", False), bool):
        problem(422, "assets_preview must be a boolean.")
    if not isinstance(settings.get("assets_approvals", False), bool):
        problem(422, "assets_approvals must be a boolean.")
    if settings.get("assets_approvals") and not settings.get("assets_preview"):
        problem(422, "Local approvals require asset register preview.")
    if settings.get("region", "us") not in ("us", "US"):
        problem(422, "Only the US JumpCloud region is supported.")


def local_scope(settings: dict) -> str:
    """Keep existing local link keys; never send this namespace to JumpCloud."""
    return (settings.get("org_id") or "single").lower()


def require_new_feed(db: Session) -> None:
    if db.scalar(select(Integration.id).where(Integration.provider == "jumpcloud")) is not None:
        problem(409, "Only one JumpCloud integration is supported, including disabled feeds.")
    if has_inventory(db):
        problem(409, "Existing JumpCloud inventory must be reviewed before reconnecting.")


def has_inventory(db: Session) -> bool:
    return any(
        db.scalar(select(model.id).where(model.source == "jumpcloud").limit(1)) is not None
        for model in (Asset, Person)
    )


def require_inventory_scope(db: Session, integration_id: int, org: str) -> None:
    # Legacy sync still uses provider-wide identity maps. Mixed provenance is unsafe.
    foreign = select(SourceLink.id).where(or_(
        SourceLink.integration_id != integration_id,
        func.lower(SourceLink.organization_id) != org.lower(),
    )).limit(1)
    if db.scalar(foreign) is not None:
        problem(409, "Inventory contains links from another organization. Review scope first.")


def require_single_feed(db: Session, integration: Integration, *, replacing: bool = False) -> None:
    """Recheck persisted scope, not the session's cached integration, on each call."""
    if integration.provider != "jumpcloud":
        return
    feeds = db.execute(
        select(Integration.id, Integration.settings_encrypted)
        .where(Integration.provider == "jumpcloud")
        .limit(2)
    ).all()
    if feeds != [(integration.id, integration.settings_encrypted)]:
        problem(409, "JumpCloud integration is missing, changed or ambiguous. Review its scope.")
    if not replacing:
        stored = decrypt_settings(integration.settings_encrypted)
        stored.pop("org_id", None)  # Pre-1.3.5 local namespace, not a connection option.
        validate_settings(stored)
