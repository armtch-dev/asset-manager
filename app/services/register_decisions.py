"""Review one register record. The browser never supplies a price, date or owner."""

import hashlib
import json
from datetime import date
from decimal import Decimal
from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.errors import problem
from app.models import Asset, Category, Location, RegisterDecision, SourceLink
from app.schemas.assets import AssetCreate, AssetRead
from app.services import assets, integrations, jumpcloud_scope
from app.services import jumpcloud_register as register
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.webhooks import emit


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    token: str = Field(min_length=1, max_length=1024)
    field: Literal["purchase_date", "warranty_expires", "cost", "deployed_date", "location", "link"]
    action: Literal["accept", "reject", "ignore", "pin", "reset", "link", "unlink", "import"]
    reason: str = Field(min_length=1, max_length=400)
    target_id: int | None = Field(None, gt=0, le=2147483647)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _signer():
    return URLSafeTimedSerializer(get_settings().secret_key, salt="register-review-v1")


def _targets(db, kind, row, field_values):
    """Only unclaimed local records are candidates. Serial conflicts never establish identity."""
    if kind == "locations":
        taken = select(SourceLink.location_id).where(SourceLink.location_id.is_not(None))
        return {str(loc.id): loc.name for loc in db.scalars(
            select(Location).where(Location.id.not_in(taken)).order_by(Location.name)
        )}
    taken = select(SourceLink.asset_id).where(SourceLink.asset_id.is_not(None))
    query = select(Asset).where(Asset.deleted_at.is_(None), Asset.id.not_in(taken),
                                Asset.source == "manual").order_by(Asset.asset_tag)
    if kind == "accessories":
        query = query.join(Category).where(Category.name == "Accessories")
    else:
        if not row["serial"] or not field_values.get("Serial Number"):
            return {}
    return {str(a.id): f"{a.asset_tag} · {a.name}" for a in db.scalars(query)
            if kind == "accessories" or (a.serial_number or "").strip().lower() == row["serial"].lower()}


def _proposal(db, integration_id, kind, record_id, actor, *, submission=None):
    if actor.role != "admin":
        problem(403, "Administrator access required.")
    if len(record_id) > 100:
        problem(422, "Register ID is too long.")
    feed = integrations.get_integration(db, integration_id)
    snapshot = register.snapshot(db, integration_id, kind, approval=True)
    org, _, labels, records = snapshot
    record = next((r for r in records if r["id"] == record_id), None)
    if not record:
        problem(409, "This register record is no longer available. Refresh the comparison.")
    if submission:
        # Network reads are complete. Serialize decisions and sync for this feed before rechecking.
        if db.get_bind().dialect.name == "sqlite":
            integrations._lock_integration_writes(db)
        encrypted = feed.settings_encrypted
        db.refresh(feed, with_for_update=True)
        if feed.settings_encrypted != encrypted:
            problem(409, "Integration changed. Refresh before approving.")
        jumpcloud_scope.require_single_feed(db, feed)
        if submission.action == "link" and submission.target_id:
            if kind == "locations":
                db.get(Location, submission.target_id, with_for_update=True, populate_existing=True)
            else:
                assets._asset_for_update(db, submission.target_id)
    jumpcloud_scope.require_inventory_scope(db, integration_id, org)
    report = register.compare_snapshot(db, integration_id, kind, *snapshot)
    row = next(r for r in report["rows"] if r["id"] == record_id)
    scope = {"integration_id": integration_id, "organization_id": org,
             "resource_kind": register.SCOPES[kind].lower(), "external_id": record_id}
    link = db.scalar(select(SourceLink).filter_by(**scope))
    decisions = {d.field: d for d in db.scalars(select(RegisterDecision).filter_by(**scope))}
    fields = register._values(record, labels)
    asset = None
    if row["asset_id"]:
        asset = (assets._asset_for_update(db, row["asset_id"]) if submission
                 else assets.get_asset(db, row["asset_id"], include_deleted=False))
    target = asset.id if asset else link.location_id if link else None
    if target and kind != "locations":
        # Pins belong to the local asset, even if its register ID is replaced.
        pins = db.scalars(select(RegisterDecision).filter_by(
            integration_id=integration_id, organization_id=org, target_id=target, action="pinned"
        ))
        for pin in pins:
            decisions[pin.field] = pin
    choices = {}
    options = {}
    evidence = row["evidence"]
    identity_conflict = any(issue in {
        "Duplicate system ID", "Conflicting source links", "Deleted local asset", "Duplicate serial",
        "Serial mismatch", "Invalid register serial", "Location cycle", "Missing parent",
    } for issue in row["issues"])
    if asset and not link and db.scalar(select(SourceLink.id).where(
        SourceLink.asset_id == asset.id, SourceLink.resource_kind.in_(("device", "accessory"))
    )):
        identity_conflict = True
        row["issues"].append("Already linked to another register record")
    if asset and "Serial belongs to another record" in row["issues"]:
        identity_conflict = True

    def offer(field, current, proposed, actions):
        decision = decisions.get(field)
        fingerprint = register.field_fingerprint(target, field, proposed)
        state = None
        if decision and decision.target_id == target and (
            decision.action == "pinned" or (
                decision.action in ("rejected", "ignored") and decision.fingerprint == fingerprint
            )
        ):
            state = decision.action
            actions = ["reset"]
        choices[field] = {"current": current, "proposed": proposed, "actions": actions,
                          "state": state, "fingerprint": fingerprint}

    if link:
        offer("link", link.asset_id or link.location_id, None, ["unlink"])
    elif not identity_conflict:
        if asset:
            options = {str(asset.id): f"{asset.asset_tag} · {asset.name}"}
        else:
            options = _targets(db, kind, row, fields)
        # A register record with pinned decisions cannot transfer those pins to a new asset.
        for saved in decisions.values():
            if saved.action == "pinned":
                options = {key: name for key, name in options.items() if key == str(saved.target_id)}
        actions = ["link"] if options else []
        if (kind == "accessories" and 0 < len(register._text(fields.get("Name"))) <= 200
                and db.scalar(select(Category.id).where(Category.name == "Accessories"))
                and not (decisions.get("link") and decisions["link"].action == "unlinked")):
            actions.append("import")
        if actions:
            offer("link", None, row["name"], actions)
    if asset and not identity_conflict and link:
        proposals = {}
        for field in ("purchase_date", "warranty_expires"):
            if field in evidence:
                day = getattr(asset, field)
                proposals[field] = (day.isoformat() if day else None, evidence[field])
        deployed = (asset.custom_fields or {}).get("deployed_date")
        if evidence.get("deployed_date") and deployed in (None, ""):
            proposals["deployed_date"] = (None, evidence["deployed_date"])
        if "cost" in evidence:
            amount = Decimal(evidence["cost"])
            if amount.as_tuple().exponent >= -2:
                current = f"{asset.cost:.2f} {asset.currency}" if asset.cost is not None else None
                proposals["cost"] = (current, f"{amount:.2f} {evidence['currency']}")
        location_ref = register._reference(fields.get("Location"), "location")
        if location_ref:
            mapped = db.scalar(select(SourceLink).filter_by(
                integration_id=integration_id, organization_id=org, resource_kind="location",
                external_id=location_ref,
            ))
            if mapped:
                location = db.get(Location, mapped.location_id, with_for_update=bool(submission))
                current = asset.location
                proposals["location"] = (
                    {"id": current.id, "name": current.name} if current else None,
                    {"id": location.id, "name": location.name},
                )
        for field, (current, proposed) in proposals.items():
            if current != proposed:
                offer(field, current, proposed, ["accept", "reject", "ignore", "pin"])
    review = {"name": row["name"], "tag": row["tag"], "issues": row["issues"],
              "linked": bool(link), "kind": kind, "record_id": record_id,
              "owner_suggestion": evidence.get("owner") if register._reference(fields.get("Owner"), "user") else None,
              "choices": choices, "targets": options}
    digest = _digest([scope, actor.kind, actor.id, feed.settings_encrypted, record.get("jcSystemId"),
                      link.id if link else None, target,
                      report["configurations"], fields, review, asset.updated_at if asset else None,
                      {k: d.revision for k, d in decisions.items()}])
    return review, digest, scope, link, asset, decisions, fields


def review(db: Session, integration_id: int, kind: register.Kind, record_id: str, actor: Actor):
    result, digest, *_ = _proposal(db, integration_id, kind, record_id, actor)
    return {**result, "token": _signer().dumps(digest)}


def decide(db: Session, integration_id: int, kind: register.Kind, record_id: str,
           actor: Actor, payload: Decision) -> dict:
    try:
        expected = _signer().loads(payload.token, max_age=900)
    except BadSignature:
        problem(409, "This review expired or is invalid. Open a fresh review.")
    review, digest, scope, link, asset, decisions, fields = _proposal(
        db, integration_id, kind, record_id, actor, submission=payload
    )
    if expected != digest:
        problem(409, "This record changed. Refresh and review the current values.")
    field, action = payload.field, payload.action
    if action != "link" and payload.target_id is not None:
        problem(422, "Only linking accepts a target record.")
    choice = review["choices"].get(field)
    if not choice or action not in choice["actions"]:
        problem(409, "This action is not available for the reviewed field.")
    target = asset.id if asset else link.location_id if link else None
    before = after = choice["current"]
    if action == "link":
        if str(payload.target_id) not in review["targets"]:
            problem(422, "Choose a matching local record.")
        target = payload.target_id
        if kind == "locations":
            db.add(SourceLink(**scope, location_id=target))
        else:
            asset = assets._asset_for_update(db, target)
            db.add(SourceLink(**scope, asset_id=target))
        after = target
    elif action == "unlink":
        db.delete(link)
        after = None
    elif action == "import":
        category = db.scalar(select(Category).where(Category.name == "Accessories"))
        model = register._text(fields.get("Model"))
        asset = assets.stage_asset(db, AssetCreate(
            name=review["name"], category_id=category.id, model=model if 0 < len(model) <= 150 else None,
        ), actor)
        target = after = asset.id
        db.add(SourceLink(**scope, asset_id=target))
    elif action == "accept":
        after = choice["proposed"]
        if field == "cost":
            amount, asset.currency = after.split()
            asset.cost = Decimal(amount)
        elif field == "location":
            asset.location_id = after["id"]
        elif field == "deployed_date":
            asset.custom_fields = {**(asset.custom_fields or {}), field: after}
        else:
            setattr(asset, field, date.fromisoformat(after))
    decision = decisions.get(field)
    if decision and decision.external_id != record_id:
        # Release a pin made against a previous upstream ID without losing its history.
        decision.action = "reset"
        decision.revision += 1
        decision = db.scalar(select(RegisterDecision).filter_by(**scope, field=field))
    if not decision:
        decision = RegisterDecision(**scope, field=field, revision=1)
        db.add(decision)
    else:
        decision.revision += 1
    decision.action = {"accept": "accepted", "reject": "rejected", "ignore": "ignored",
                       "pin": "pinned", "reset": "reset", "link": "linked", "unlink": "unlinked",
                       "import": "imported"}[action]
    decision.fingerprint = choice["fingerprint"]
    decision.target_id = target
    event = {"integration_id": integration_id, "resource_kind": scope["resource_kind"],
             "external_id": record_id, "field": field, "action": decision.action,
             "target_id": target, "revision": decision.revision}
    write_audit(db, actor, "register_decision", "asset" if asset else "location", target, {
        **event, "organization_id": scope["organization_id"], "reason": payload.reason,
        "before": {field: before}, "after": {field: after}, "proposed": choice["proposed"],
    })
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        problem(409, "The mapping changed. Refresh before retrying.")
    emit("register.decided", event)
    if action == "import":
        emit("asset.created", AssetRead.from_model(asset).model_dump(mode="json"))
    return event
