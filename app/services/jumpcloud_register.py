"""Admin-only, on-demand comparison. Never run identity adoption or missing reconciliation."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.integrations import CONNECTORS, decrypt_settings
from app.integrations.base import parse_datetime
from app.integrations.jumpcloud_assets import AssetRegister
from app.models import Asset, Assignment, Location, RegisterDecision, SourceLink, SyncRun, utcnow
from app.services import integrations, jumpcloud_scope
from app.services.export import _csv_line
from app.services.sync import _serial
from app.services.warranty import warranty_proposal_from_dates

Kind = Literal["devices", "accessories", "locations"]
SCOPES = {"devices": "Device", "accessories": "Accessory", "locations": "Location"}
FIELDS = {
    "Device": ("Name", "Serial Number", "Model", "Owner", "Location", "Status", "Purchase Date",
               "Warranty Expiry Date", "Purchase Cost", "Date Deployed", "Ownership Type"),
    "Accessory": ("Name", "Tag", "Model", "Owner", "Location", "Status", "Date Deployed"),
    "Location": ("Name", "City", "Parent"),
}


@contextmanager
def _register(db, integration_id, *, approval=False):
    feed = integrations.get_integration(db, integration_id)
    if feed.provider != "jumpcloud":
        problem(404, "JumpCloud integration not found.")
    jumpcloud_scope.require_single_feed(db, feed)
    settings = decrypt_settings(feed.settings_encrypted)
    if not settings.get("assets_preview"):
        problem(409, "Enable asset register preview in the integration settings first.")
    if approval and not settings.get("assets_approvals"):
        problem(409, "Local approvals are disabled for this integration.")
    org = jumpcloud_scope.local_scope(settings)
    connector = CONNECTORS["jumpcloud"]
    try:
        with connector._http() as client:
            yield AssetRegister(client, settings), org
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 402, 403):
            problem(403, "JumpCloud denied Assets access. Check licensing and read permissions.")
        if code == 404:
            problem(404, "The requested JumpCloud resource is unavailable.")
        if code == 429:
            problem(503, "JumpCloud rate limit reached. Try again later.")
        problem(502, "JumpCloud could not complete the register request.")
    except (httpx.RequestError, ValueError):
        problem(502, "Register data was incomplete or invalid. No comparison was made.")
    jumpcloud_scope.require_single_feed(db, feed)


def capabilities(db: Session, integration_id: int) -> dict:
    """Probe each register list separately. Never turn an access failure into a zero count."""
    with _register(db, integration_id) as (register, _):
        configs = register.configurations()
        states = {}
        for kind in SCOPES:
            try:
                labels, _ = _labels(configs, kind)
                label = next(iter(labels.values()), None)
                states[kind] = "available" if register.probe(kind, label) else "empty"
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                states[kind] = {401: "inaccessible", 402: "inaccessible", 403: "inaccessible",
                                404: "unsupported", 429: "rate limited"}.get(code, "failed")
                if code == 429:
                    break
            except httpx.RequestError:
                states[kind] = "failed"
            except ValueError:
                states[kind] = "incomplete"
    return {key: states.get(key, "not checked") for key in SCOPES}


def _label_key(label):
    return re.sub(r"[\s_-]+", "", label).casefold()


def _labels(configs, kind):
    """Project original wire labels, but only map an unambiguous field per concept."""
    scope = SCOPES[kind]
    names = {_label_key(label): label for label in FIELDS[scope]}
    names[_label_key(scope + " Name")] = "Name"
    candidates = defaultdict(list)
    for config in configs:
        if config["scope"] in ("Common", scope):
            label = config["label"]
            if canonical := names.get(_label_key(label)):
                candidates[canonical].append(label)
    mapped = {}
    ambiguous = []
    for key in FIELDS[scope]:
        matches = candidates[key]
        if len(matches) == 1:
            mapped[key] = matches[0]
        elif matches:
            ambiguous.append(key)
    return mapped, ambiguous


def _values(record, labels):
    fields = record["fields"]
    return {key: fields[label]["value"] for key, label in labels.items() if label in fields}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _reference(value, expected):
    if isinstance(value, dict) and value.get("type") == expected and _text(value.get("id")):
        return _text(value["id"])
    return None


def _date(value):
    if value is None:
        return None
    # The API declares date-only values but examples also include UTC timestamps.
    if not isinstance(value, str):
        raise TypeError("Expected a calendar date")
    return datetime.fromisoformat(value).date()


def _purchase(fields, issues):
    result = {}
    for label, key in (("Purchase Date", "purchase_date"), ("Warranty Expiry Date", "warranty_expires"),
                       ("Date Deployed", "deployed_date")):
        try:
            day = _date(fields.get(label))
            if day:
                result[key] = day.isoformat()
        except (TypeError, ValueError):
            issues.append(f"Invalid {label.lower()}")
    price = fields.get("Purchase Cost")
    if price is not None:
        try:
            amount = Decimal(str(price["amount"]))
            currency = _text(price["currency"])
            if (not amount.is_finite() or not 0 <= amount <= Decimal("9999999999.99")
                    or not re.fullmatch("[A-Z]{3}", currency)):
                raise ValueError
            result.update(cost=str(amount), currency=currency)
        except (InvalidOperation, ValueError, TypeError, KeyError):
            issues.append("Invalid purchase cost")
    return result


def _location_issues(records):
    parents = {key: _reference(f.get("Parent"), "location") for key, f in records.items()}
    issues = {}
    for key in parents:
        path = set()
        current = key
        while current and current not in issues:
            if current in path:
                issues[current] = "Location cycle"
                break
            if current not in parents:
                issues[current] = "Missing parent"
                break
            path.add(current)
            current = parents[current]
        for item in path:
            issues[item] = issues.get(current)
    return issues


def snapshot(db: Session, integration_id: int, kind: Kind, *, approval=False):
    with _register(db, integration_id, approval=approval) as (register, org):
        configs = register.configurations()
        labels, ambiguous = _labels(configs, kind)
        if approval and (not labels or "Serial Number" in ambiguous or "Name" in ambiguous):
            problem(409, "Cannot safely approve this record. Check the register identity fields.")
        records = register.inventory(kind, list(labels.values()))
    return org, configs, labels, records


def compare(db: Session, integration_id: int, kind: Kind = "devices") -> dict:
    return compare_snapshot(db, integration_id, kind, *snapshot(db, integration_id, kind))


def field_fingerprint(target, field, proposed):
    return hashlib.sha256(json.dumps([target, field, proposed], sort_keys=True).encode()).hexdigest()


def compare_snapshot(db, integration_id, kind, org, configs, labels, records):
    scope = SCOPES[kind].lower()
    all_links = db.scalars(select(SourceLink)).all()
    links = [link for link in all_links if link.integration_id == integration_id
             and link.organization_id.lower() == org]
    linked = {(link.resource_kind, link.external_id): link for link in links}
    # A legacy ID is not evidence of scope when a scoped identity exists.
    scoped_assets = {link.asset_id for link in all_links if link.asset_id and link.resource_kind == "system"}
    scoped_people = {link.person_id for link in all_links if link.person_id}
    assets = db.scalars(select(Asset).options(
        selectinload(Asset._current_assignment).selectinload(Assignment.person),
        selectinload(Asset.computer_detail),
    )).all() if kind != "locations" else []
    by_id = {a.id: a for a in assets}
    local_ids = {link.asset_id for link in links if link.asset_id}
    foreign_assets = {link.asset_id for link in all_links if link.asset_id} - local_ids
    systems = {a.external_id: a for a in assets if a.source == "jumpcloud" and a.external_id
               and a.id not in scoped_assets and a.id not in foreign_assets}
    for link in links:
        if kind == "devices" and link.resource_kind == "system":
            if link.external_id in systems and systems[link.external_id].id != link.asset_id:
                problem(409, "Conflicting local system links. Review the integration scope.")
            if link.asset_id not in by_id:
                problem(409, "A linked asset is no longer available. Refresh before comparing.")
            systems[link.external_id] = by_id[link.asset_id]
    serials = defaultdict(list)
    for asset in assets:
        if asset.id in foreign_assets:
            continue
        serial = _serial(asset.serial_number)
        if serial:
            serials[serial.lower()].append(asset)
    values = {r["id"]: _values(r, labels) for r in records}
    parents = _location_issues(values) if kind == "locations" else {}
    repeated = Counter(r.get("jcSystemId") for r in records)
    serial_counts = Counter((_serial(f.get("Serial Number")) or "").lower() for f in values.values())
    decisions = defaultdict(dict)
    for decision in db.scalars(select(RegisterDecision).filter_by(
        integration_id=integration_id, organization_id=org, resource_kind=scope,
    )):
        if decision.action in ("pinned", "ignored", "rejected"):
            decisions[decision.external_id][decision.field] = decision
    rows = []
    represented = set()
    for record in records:
        key = record["id"]
        fields = values[key]
        issues = []
        system = record.get("jcSystemId") if kind == "devices" else None
        asset = systems.get(system)
        if system and repeated[system] > 1:
            issues.append("Duplicate system ID")
        link = linked.get((scope, key))
        if link and link.asset_id:
            target = by_id.get(link.asset_id)
            if not target or (asset and asset.id != link.asset_id) or (
                system and not asset and target.source == "jumpcloud" and target.external_id != system
            ):
                issues.append("Conflicting source links")
                asset = None
            else:
                asset = target
        if asset and asset.deleted_at:
            issues.append("Deleted local asset")
            asset = None
        serial = _serial(fields.get("Serial Number"))
        if serial:
            matches = serials[serial.lower()]
            if serial_counts[serial.lower()] > 1 or len(matches) > 1:
                issues.append("Duplicate serial")
            elif asset and asset.serial_number and asset.serial_number.strip().lower() != serial.lower():
                issues.append("Serial mismatch")
            elif matches and matches[0] is not asset:
                issues.append("Serial belongs to another record")
        if kind == "devices" and fields.get("Serial Number") and not serial:
            issues.append("Invalid register serial")
        if parents.get(key):
            issues.append(parents[key])
        for field, expected in (("Owner", "user"), ("Location", "location"), ("Parent", "location")):
            if fields.get(field) is None:
                continue
            ref = _reference(fields[field], expected)
            if not ref:
                issues.append(f"Unresolved {field.lower()}")
            elif asset and field == "Owner":
                holder = asset.open_assignment.person if asset.open_assignment else None
                owner_link = linked.get(("user", ref))
                if not holder or (holder.id != owner_link.person_id if owner_link else
                                  holder.id in scoped_people or holder.source != "jumpcloud"
                                  or holder.external_id != ref):
                    issues.append("Owner differs from holder")
            elif asset and field == "Location":
                location = linked.get(("location", ref))
                if not location or location.location_id != asset.location_id:
                    issues.append("Location needs review")
        evidence = _purchase(fields, issues)
        for label in ("Model", "City", "Tag"):
            if value := _text(fields.get(label)):
                evidence[label.lower()] = value
        for label in ("Owner", "Location", "Parent", "Status", "Ownership Type"):
            value = fields.get(label)
            if isinstance(value, dict) and _text(value.get("name")):
                evidence[label.lower().replace(" ", "_")] = _text(value["name"])
        if asset:
            if "deployed_date" in evidence and (asset.custom_fields or {}).get("deployed_date") in (None, ""):
                issues.append("Deployed date differs")
            for field in ("purchase_date", "warranty_expires"):
                if field in evidence and str(getattr(asset, field)) != evidence[field]:
                    issues.append(field.replace("_", " ").capitalize() + " differs")
            if "cost" in evidence and (asset.cost != Decimal(evidence["cost"])
                                       or asset.currency != evidence["currency"]):
                issues.append("Purchase cost differs")
        if asset:
            if not (system and repeated[system] > 1):
                represented.add(asset.id)
            if detail := asset.computer_detail:
                if detail.last_contact_at:
                    evidence["last_contact"] = detail.last_contact_at.isoformat()
                if collected := parse_datetime(_text((detail.raw or {}).get("systemInsightsCollectedAt"))):
                    evidence["hardware_collected"] = collected.isoformat()
            if link:
                evidence["link_last_seen"] = link.last_seen_at.isoformat()
        resolved = {}
        if asset and link:
            for field, decision in decisions[key].items():
                if decision.target_id != asset.id:
                    continue
                proposed = evidence.get(field)
                if field == "cost" and proposed is not None:
                    proposed = f"{Decimal(proposed):.2f} {evidence['currency']}"
                if field == "location":
                    ref = _reference(fields.get("Location"), "location")
                    mapped = linked.get(("location", ref))
                    if mapped:
                        location = db.get(Location, mapped.location_id)
                        proposed = {"id": location.id, "name": location.name}
                if proposed is not None and (decision.action == "pinned" or
                        decision.fingerprint == field_fingerprint(asset.id, field, proposed)):
                    resolved[field] = decision.action
                    issue = {"cost": "Purchase cost differs", "location": "Location needs review"}.get(
                        field, field.replace("_", " ").capitalize() + " differs"
                    )
                    if issue in issues:
                        issues.remove(issue)
        state = "review" if issues else "linked" if asset or link else "register_only"
        rows.append({"id": key, "decisions": resolved, "name": _text(fields.get("Name")) or key, "system_id": system,
                     "asset_id": asset.id if asset else None, "tag": asset.asset_tag if asset else None,
                     "serial": serial, "state": state, "issues": issues, "evidence": evidence})
    if kind == "devices":
        for system, asset in systems.items():
            if asset.id not in represented and not asset.deleted_at:
                represented.add(asset.id)
                rows.append({"id": None, "name": asset.name, "asset_id": asset.id,
                             "system_id": system, "tag": asset.asset_tag, "serial": asset.serial_number,
                             "state": "system_only", "issues": [], "evidence": {}})
    last = db.scalar(select(SyncRun.finished_at).where(
        SyncRun.integration_id == integration_id, SyncRun.status == "success",
    ).order_by(SyncRun.finished_at.desc()).limit(1))
    _, ambiguous = _labels(configs, kind)
    return {"kind": kind, "checked_at": utcnow(), "last_sync": last, "fields": list(labels.values()),
            "ambiguous_fields": ambiguous,
            "configurations": [{"id": c["id"], "scope": c["scope"], "label": c["label"]}
                               for c in configs if c["scope"] in ("Common", SCOPES[kind])
                               and c["label"] in labels.values()],
            "counts": dict(Counter(row["state"] for row in rows)), "rows": rows}


def history(db: Session, integration_id: int, kind: Kind, record_id: str) -> list[dict]:
    with _register(db, integration_id) as (register, _):
        events = register.history(kind, record_id)
    return [{key: _text(event.get(key)) for key in ("eventType", "occurredAt", "actionSource")}
            for event in events]


def summary(db: Session, integration_id: int, system_id: str) -> dict:
    with _register(db, integration_id) as (register, _):
        data = register.summary(system_id)
    if not data:
        problem(404, "No JumpCloud asset record for this system.")
    issues = []
    fields = _purchase({"Warranty Expiry Date": data.get("warrantyExpiredDate"),
                        "Date Deployed": data.get("deployedDate"),
                        "Purchase Cost": data.get("purchaseCost")}, issues)
    expiry = fields.get("warranty_expires")
    proposal = warranty_proposal_from_dates(
        purchase_date=None, warranty_expires=date.fromisoformat(expiry), source="jumpcloud_assets"
    ) if expiry else None
    return {"id": data["id"], "evidence": fields, "warranty": proposal, "issues": issues,
            "accessories": data.get("connectedAccessoryCount"),
            "ownership": _text((data.get("ownershipType") or {}).get("name")),
            "status": _text((data.get("assetStatus") or {}).get("name"))}


def export(report: dict):
    yield _csv_line(["state", "register_id", "system_id", "tag", "name", "serial", "issues"])
    for row in report["rows"]:
        values = [row[key] for key in ("state", "id", "system_id", "tag", "name", "serial")]
        values.append("; ".join(row["issues"]))
        yield _csv_line(["'" + v if v and v.lstrip().startswith(("=", "+", "-", "@")) else v
                         for v in values])
