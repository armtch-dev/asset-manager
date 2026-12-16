"""Admin-reviewed JumpCloud identity exceptions scoped to one complete snapshot."""

import hashlib
import json
from collections import defaultdict
from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.errors import problem
from app.integrations import decrypt_settings
from app.integrations.jumpcloud import SYSTEM_INFO_PATH
from app.models import Asset, IdentityConflict, Integration, SourceLink, SyncRun
from app.services.audit import write_audit
from app.services.auth import Actor
from app.services.jumpcloud_scope import local_scope, require_inventory_scope, require_single_feed


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    token: str = Field(min_length=1, max_length=1024)
    action: Literal["primary", "separate", "reopen"]
    primary_id: str | None = Field(None, max_length=100)
    reason: str = Field(min_length=1, max_length=400)


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _groups(devices, serials, uuids):
    # Connected components: a shared serial and a shared UUID can span different pairs.
    index = defaultdict(list)
    for key in devices:
        if serials[key]:
            index["serial", serials[key]].append(key)
        if uuids[key]:
            index["uuid", uuids[key]].append(key)
    pending = set(devices)
    for key in sorted(devices):
        if key not in pending:
            continue
        members, stack = [], [key]
        while stack:
            current = stack.pop()
            if current not in pending:
                continue
            pending.remove(current)
            members.append(current)
            stack.extend(index.pop(("serial", serials[current]), []))
            stack.extend(index.pop(("uuid", uuids[current]), []))
        if len(members) > 1:
            yield sorted(members)


def _matches(left, right):
    return left == right if left and right else None


def _feed_identity(feed):
    settings = decrypt_settings(feed.settings_encrypted)
    return _digest([local_scope(settings), settings.get("api_key")])


def _local_identity(asset):
    return _digest([asset.id, asset.source, asset.external_id, asset.serial_number, asset.deleted_at,
                    (asset.computer_detail.raw or {}).get("systemInsightsUUID") if asset.computer_detail else None])


def reconcile(db, feed, devices, maps, connector, actor, lines):
    """Update the review queue atomically with sync. Never pick a winner by recency."""
    from app.services.sync import _hardware_uuid, _serial

    existing = {c.group_key: c for c in db.scalars(select(IdentityConflict).filter_by(
        integration_id=feed.id
    ).with_for_update())}
    by_id = {d.external_id: d for d in devices}
    serials = {k: (_serial(d.serial_number) or "").lower() for k, d in by_id.items()}
    uuids = {k: _hardware_uuid(d.raw) for k, d in by_id.items()}
    states = getattr(connector, "mdm_states", {})
    # A saved exception cannot override a system link that points elsewhere.
    system_links = {link.external_id: link.asset_id for link in db.scalars(select(SourceLink).filter_by(
        integration_id=feed.id, resource_kind="system"
    ))}
    feed_identity = _feed_identity(feed)
    incomplete = SYSTEM_INFO_PATH in getattr(connector, "unavailable", set())
    for group in list(existing.values()):
        if group.state == "closed":
            continue
        members = {c["system_id"] for c in group.candidates}
        if incomplete or any(c.get("_uuid_seen") and not uuids.get(c["system_id"])
                             for c in group.candidates if c["system_id"] in by_id):
            maps.blocked_ids.update(members)
            existing.pop(group.group_key)
            group.candidates = [{**c, "_paused": True} for c in group.candidates]
            group.revision += 1
            lines.append(f"warning: identity group #{group.id} paused: missing System Insights evidence")
    for ids in _groups(by_id, serials, uuids):
        if maps.blocked_ids.intersection(ids):
            maps.blocked_ids.update(ids)
            continue
        key = _digest(ids)
        group = existing.pop(key, None)
        if group is None:
            group = IdentityConflict(integration_id=feed.id, group_key=key, state="open", revision=1)
            db.add(group)
        reasons = []
        same_serial = any(serials[k] in maps.snapshot_serials for k in ids)
        same_uuid = any(uuids[k] in maps.snapshot_uuids for k in ids)
        if same_serial:
            reasons.append("Duplicate serial number")
        if same_uuid:
            reasons.append("Duplicate hardware UUID")
        candidates = []
        evidence = []
        for k in ids:
            device = by_id[k]
            serial, uuid = serials[k], uuids[k]
            owner = maps.by_serial.get(serial)
            linked = maps.by_external_id.get(k)
            asset = linked or owner
            detail = asset.computer_detail if asset else None
            old_serial = (_serial(asset.serial_number) or "").lower() if asset else None
            old_uuid = _hardware_uuid(detail.raw) if detail else None
            reported = (_serial(device.raw.get("systemInsightsSerial")) or "").lower()
            unsafe = (not asset or (not linked and asset.external_id not in ids)
                      or asset.deleted_at is not None or asset.source != "jumpcloud"
                      or serial in maps.reserved_serials or not serial or serial != old_serial
                      or owner is not asset or (reported and reported != serial)
                      or (old_uuid and old_uuid != uuid) or len(k) > 100)
            evidence.append([k, serial, uuid, reported, asset.id if asset else None, bool(unsafe)])
            candidates.append({
                "system_id": k, "hostname": device.hostname or device.raw.get("displayName"),
                "model": device.model, "agent_version": device.agent_version,
                "last_contact_at": device.last_contact_at.isoformat() if device.last_contact_at else None,
                "mdm": states.get(k, "unknown"), "linked": bool(linked),
                "asset_id": asset.id if asset else None, "tag": asset.asset_tag if asset else None,
                "serial_match": _matches(serial, old_serial), "uuid_match": _matches(uuid, old_uuid),
                "recommended": False, "_uuid_seen": bool(uuid),
                "_feed": feed_identity,
                "_local": _local_identity(asset) if asset else None,
            })
        asset_ids = {c["asset_id"] for c in candidates}
        group.asset_id = candidates[0]["asset_id"] if len(asset_ids) == 1 else None
        known_uuids = {uuids[k] for k in ids if uuids[k]}
        safe = not incomplete and not any(item[-1] for item in evidence)
        safe = safe and all(
            maps.by_external_id.get(system) and maps.by_external_id[system].id == asset_id
            for system, asset_id in system_links.items() if system in ids or asset_id in asset_ids
        )
        safe = safe and all(maps.uuid_owners.get(u, set()) <= asset_ids for u in known_uuids)
        primary = bool(safe and same_serial and group.asset_id and len(known_uuids) <= 1
                       and len({serials[k] for k in ids}) == 1
                       and all(u not in maps.ambiguous_uuids and (
                           u not in maps.by_uuid or maps.by_uuid[u].id == group.asset_id
                       ) for u in known_uuids))
        separate = bool(safe and not same_serial and same_uuid and len(asset_ids) == len(ids)
                        and all(c["linked"] for c in candidates))
        for candidate in candidates:
            candidate["_decision"] = "primary" if primary else "separate" if separate else None
        if not primary and not separate:
            reasons.append("Resolve conflicting or incomplete identity evidence upstream first")
        if primary:
            contacts = [by_id[k].last_contact_at for k in ids if by_id[k].last_contact_at]
            latest = max(contacts, default=None)
            if latest and contacts.count(latest) == 1:
                for candidate in candidates:
                    candidate["recommended"] = by_id[candidate["system_id"]].last_contact_at == latest
        fingerprint = _digest([evidence, primary, separate, feed_identity])
        if group.fingerprint != fingerprint or group.state == "closed":
            if group.state in ("primary", "separate"):
                write_audit(db, actor, "identity_reopened", "integration", feed.id,
                            {"group_id": group.id, "reason": "Identity evidence changed"})
            group.state, group.primary_id = "open", None
        if group.id and (group.fingerprint != fingerprint or group.candidates != candidates):
            group.revision += 1
        group.fingerprint, group.candidates, group.reasons = fingerprint, candidates, reasons
        if group.state == "primary" and primary:
            winner = maps.by_external_id.get(group.primary_id)
            if winner and winner.id == group.asset_id:
                maps.historical.update(k for k in ids if k != group.primary_id)
                maps.approved_primary.add(group.primary_id)
            else:
                group.state, group.primary_id = "open", None
        if group.state == "separate" and separate:
            maps.separate.update(ids)
        if group.state != "open":
            lines.append(f"info: applied identity decision #{group.id} ({group.state})")
    missing = {a.id for k, a in maps.by_external_id.items() if k not in by_id and not a.deleted_at}
    for group in existing.values():
        if group.state != "closed":
            remaining = {c["system_id"] for c in group.candidates} & by_id.keys()
            if remaining and group.asset_id in missing:
                # Do not implicitly promote an old enrollment if its primary disappears.
                maps.blocked_ids.update(remaining)
                if group.state != "open":
                    write_audit(db, actor, "identity_reopened", "integration", feed.id,
                                {"group_id": group.id, "reason": "Primary absent"})
                group.state, group.primary_id = "open", None
                group.revision += 1
                group.candidates = [{**c, "_paused": True} for c in group.candidates]
                group.reasons = ["Linked primary absent. Check the active enrollment in JumpCloud."]
                lines.append(f"warning: identity group #{group.id} paused: primary absent")
                continue
            group.state, group.primary_id = "closed", None
            group.revision += 1
            group.candidates = []
            write_audit(db, actor, "identity_closed", "integration", feed.id,
                        {"group_id": group.id, "reason": "Duplicate set no longer observed"})


def dashboard(db):
    return db.execute(select(IdentityConflict.integration_id, func.count()).where(
        IdentityConflict.state == "open"
    ).group_by(IdentityConflict.integration_id)).first() or (None, 0)


def _signer():
    return URLSafeTimedSerializer(get_settings().secret_key, salt="jumpcloud-identity-review")


def _feed(db, feed_id, actor, *, lock=False):
    if actor.role != "admin":
        problem(403, "Administrator access required.")
    if lock and db.get_bind().dialect.name == "sqlite":
        db.execute(update(Integration).where(Integration.id == feed_id).values(updated_at=Integration.updated_at))
    feed = db.get(Integration, feed_id, with_for_update=lock, populate_existing=True)
    if not feed or feed.provider != "jumpcloud":
        problem(404, "JumpCloud integration not found.")
    require_single_feed(db, feed)
    require_inventory_scope(db, feed_id, local_scope(decrypt_settings(feed.settings_encrypted)))
    return feed


def _present(feed, group, actor, local):
    candidates = group.candidates
    tags = {c["tag"] for c in candidates}
    paused = any(c.get("_paused") for c in candidates)
    eligible = group.state == "open" and not paused and candidates[0].get("_feed") == _feed_identity(feed) and all(
        c["asset_id"] in local and c.get("_local") == _local_identity(local[c["asset_id"]])
        for c in candidates
    )
    current = [(key, local[key].updated_at) for key in sorted(
        {c["asset_id"] for c in candidates if c["asset_id"] in local}
    )]
    action = candidates[0].get("_decision") if eligible else None
    digest = _digest([actor.kind, actor.id, feed.id, feed.settings_encrypted, group.id, group.revision,
                      group.fingerprint, group.state, group.primary_id, current])
    return {"id": group.id, "state": group.state, "primary_id": group.primary_id,
            "asset_id": group.asset_id, "tag": candidates[0]["tag"] if len(tags) == 1 else None,
            "reasons": (group.reasons + ["Paused until the next complete identity snapshot"]
                        if paused else group.reasons), "token": _signer().dumps(digest),
            "candidates": [{k: v for k, v in c.items() if not k.startswith("_")} for c in candidates],
            "can_primary": action == "primary", "can_separate": action == "separate"}


def list_groups(db: Session, integration_id: int, actor: Actor) -> list[dict]:
    feed = _feed(db, integration_id, actor)
    groups = db.scalars(select(IdentityConflict).where(
        IdentityConflict.integration_id == feed.id, IdentityConflict.state != "closed"
    ).order_by(IdentityConflict.state, IdentityConflict.id)).all()
    ids = {c["asset_id"] for g in groups for c in g.candidates if c["asset_id"]}
    local = {a.id: a for a in db.scalars(select(Asset).where(Asset.id.in_(ids)).options(
        selectinload(Asset.computer_detail)))}
    return [_present(feed, g, actor, local) for g in groups]


def resolve(db: Session, integration_id: int, conflict_id: int, payload: Resolution, actor: Actor):
    feed = _feed(db, integration_id, actor, lock=True)
    group = db.scalar(select(IdentityConflict).filter_by(
        id=conflict_id, integration_id=feed.id
    ).with_for_update())
    if not group or group.state == "closed":
        problem(404, "Conflict no longer available.")
    latest = db.scalar(select(SyncRun).filter_by(integration_id=feed.id).order_by(SyncRun.id.desc()))
    if not latest or latest.status != "success":
        problem(409, "Wait for a successful sync and reopen the comparison.")
    ids = {c["asset_id"] for c in group.candidates if c["asset_id"]}
    local = {a.id: a for a in db.scalars(select(Asset).where(Asset.id.in_(ids)).order_by(
        Asset.id).with_for_update().execution_options(populate_existing=True))}
    data = _present(feed, group, actor, local)
    try:
        if _signer().loads(payload.token, max_age=900) != _signer().loads(data["token"]):
            problem(409, "Evidence changed. Refresh before deciding.")
    except BadSignature:
        problem(409, "Invalid or expired review. Refresh before deciding.")
    old_state, old_primary = group.state, group.primary_id
    if payload.action != "primary" and payload.primary_id is not None:
        problem(422, "Only a primary decision accepts a system ID.")
    if payload.action == "reopen":
        if group.state == "open":
            problem(409, "Already open.")
        group.state, group.primary_id = "open", None
    else:
        if not data["can_" + payload.action] or any(a.deleted_at or a.source != "jumpcloud" for a in local.values()):
            problem(409, "This conflict cannot be resolved safely with that action.")
        if payload.action == "primary":
            selected = payload.primary_id
            members = {c["system_id"] for c in group.candidates}
            asset = local[group.asset_id]
            if selected not in members or asset.external_id not in members:
                problem(409, "Choose a system from the current group.")
            links = db.scalars(select(SourceLink).filter_by(integration_id=feed.id, resource_kind="system")
                               .where(or_(SourceLink.external_id.in_(members),
                                          SourceLink.asset_id == asset.id))).all()
            if any(link.asset_id != asset.id or link.external_id != selected for link in links):
                problem(409, "Review existing system links before changing the primary.")
            if selected != asset.external_id:
                write_audit(db, actor, "identity_relink", "asset", asset.id,
                            {"before": {"external_id": asset.external_id}, "after": {"external_id": selected},
                             "reason": payload.reason, "group_id": group.id})
                asset.external_id = selected
            group.primary_id = selected
            group.candidates = [
                {**c, "linked": c["system_id"] == selected, "_local": _local_identity(asset)}
                for c in group.candidates
            ]
        group.state = payload.action
    group.revision += 1
    write_audit(db, actor, "identity_decision", "integration", feed.id, {
        "group_id": group.id, "reason": payload.reason,
        "before": {"state": old_state, "primary": old_primary},
        "after": {"state": group.state, "primary": group.primary_id},
    })
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        problem(409, "An identity is already in use. Refresh before deciding.")
    return {"id": group.id, "state": group.state, "primary_id": group.primary_id}
