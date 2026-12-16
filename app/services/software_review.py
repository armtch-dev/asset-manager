"""On-demand, admin-only software evidence. No inventory, contract or account writes."""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import problem
from app.integrations import CONNECTORS, decrypt_settings
from app.integrations.base import get_with_retry
from app.integrations.jumpcloud_saas import SaaS
from app.integrations.jumpcloud_software import fetch_installs
from app.models import Asset, Attachment, License, Person, SourceLink, utcnow
from app.services import integrations, jumpcloud_scope

Section = Literal["installed", "applications", "contracts"]
FLAGS = {"installed": "software_inventory", "applications": "saas_discovery", "contracts": "saas_finance"}


def _seats(row):
    total = row.get("total", row.get("count"))
    assigned = row.get("assigned")
    unassigned = row.get("unassigned")
    if row.get("is_unlimited"):
        return {"utilization": None, "seat_state": "unlimited"}
    if total is None or assigned is None:
        return {"utilization": None, "seat_state": "unknown"}
    if assigned > total or (unassigned is not None and assigned + unassigned != total):
        return {"utilization": None, "seat_state": "conflict"}
    return {"utilization": round(100 * assigned / total, 1) if total else None,
            "seat_state": "reported" if total else "zero"}


def _renewal(value, today):
    if not value:
        return None
    try:
        day = datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None
    return (day - today).days


def contract_report(rows: list[dict], today: date) -> dict:
    """Summary IDs are contracts, never application IDs. Sum only reported amounts."""
    totals = defaultdict(dict)
    renewal_counts = {"past": 0, "within_30": 0, "days_31_60": 0, "days_61_90": 0}
    for row in rows:
        row.update(_seats(row.get("licenses") or {}))
        row["renewal_days"] = _renewal(row.get("renewal_date"), today)
        days = row["renewal_days"]
        if days is not None and days <= 90:
            bucket = ("past" if days < 0 else "within_30" if days <= 30 else
                      "days_31_60" if days <= 60 else "days_61_90")
            renewal_counts[bucket] += 1
        currency = row.get("currency")
        if not currency:
            continue
        costs = row.get("costs") or {}
        group = totals[currency]
        for key in ("contract_cost", "estimated_cost", "saving_opportunity_cost"):
            if costs.get(key) is not None:
                group[key] = group.get(key, Decimal(0)) + Decimal(costs[key])
                group[key + "_count"] = group.get(key + "_count", 0) + 1
    rows.sort(key=lambda r: (r["renewal_days"] is None, r["renewal_days"] or 0, r["id"]))
    return {"rows": rows, "renewals": renewal_counts, "totals": {
        currency: {key: str(value) if isinstance(value, Decimal) else value
                   for key, value in amounts.items()}
        for currency, amounts in sorted(totals.items())
    }}


def _local_licenses(db, name, contract):
    """An exact title suggests a comparison, not a verified contract link."""
    if not name:
        return []
    invoices = select(Attachment.entity_id, func.count().label("n")).where(
        Attachment.entity_type == "license", Attachment.doc_type == "invoice",
    ).group_by(Attachment.entity_id).subquery()
    query = (select(License, invoices.c.n).outerjoin(invoices, invoices.c.entity_id == License.id)
             .where(License.deleted_at.is_(None), func.lower(License.software_name) == name.lower())
             .order_by(License.id))
    results = []
    for license, count in db.execute(query):
        annual = None
        if (license.status == "active" and license.total_cost is not None
                and license.billing_cycle in ("monthly", "yearly")):
            annual = license.total_cost * (12 if license.billing_cycle == "monthly" else 1)
        difference = None
        if (annual is not None and contract.get("cost") is not None
                and contract.get("currency") == license.currency):
            difference = str(Decimal(contract["cost"]) - annual)
        results.append({"id": license.id, "name": license.software_name, "status": license.status,
                        "currency": license.currency, "annual_cost": str(annual) if annual is not None else None,
                        "difference": difference, "renewal_date": license.renewal_date,
                        "seat_count": license.seat_count, "invoices": count or 0})
    return results


def _plans(db, saas, application_id, today):
    app = saas.application(application_id)
    data = saas.plans(application_id)
    contract = data.get("contract") or {}
    for plan in data["results"]:
        plan.update(_seats(plan))
        # A monthly list-price estimate is not an invoice or a guaranteed saving.
        potential = None
        if (plan["seat_state"] == "reported" and plan.get("is_unlimited") is False
                and plan.get("unassigned") is not None and plan.get("cost_per_license") is not None
                and contract.get("currency") and contract.get("term") in ("YEARLY_TERM", "MONTHLY_TERM")):
            potential = str(Decimal(plan["cost_per_license"]) * plan["unassigned"] * 12)
        plan["annual_unused_estimate"] = potential
    return {"application": app, "contract": contract, "plans": data["results"],
            "renewal_days": _renewal(contract.get("renewal_date"), today),
            "candidates": _local_licenses(db, app.get("name"), contract)}


def _local_matches(db, feed_id, section, rows):
    """Only use exact scoped IDs, never a hostname, email or software title for custody."""
    if section == "installed":
        model, label, kind, target, key = Asset, Asset.asset_tag, "system", SourceLink.asset_id, "system_id"
    else:
        model, label, kind, target, key = Person, Person.full_name, "user", SourceLink.person_id, "owner_user_id"
    links = select(SourceLink.external_id, model.id, label).join_from(
        SourceLink, model, model.id == target
    ).where(SourceLink.integration_id == feed_id, SourceLink.resource_kind == kind)
    legacy = select(model.external_id, model.id, label).where(
        model.source == "jumpcloud", model.external_id.is_not(None), model.id.not_in(
            select(target).where(SourceLink.resource_kind == kind, target.is_not(None))
        ),
    )
    if model is Asset:
        links = links.where(Asset.deleted_at.is_(None))
        legacy = legacy.where(Asset.deleted_at.is_(None))
    matches = {}
    for external, local_id, name in db.execute(legacy.union(links)):
        if external in matches:
            matches[external] = None
        else:
            matches[external] = {"id": local_id, "name": name}
    for row in rows:
        row["local"] = matches.get(row.get(key))


def report(db: Session, integration_id: int, section: Section | None = None,
           *, application_id: str | None = None) -> dict:
    feed = integrations.get_integration(db, integration_id)
    if feed.provider != "jumpcloud":
        problem(404, "JumpCloud integration not found.")
    jumpcloud_scope.require_single_feed(db, feed)
    settings = decrypt_settings(feed.settings_encrypted)
    sections = [name for name, flag in FLAGS.items() if settings.get(flag)]
    if not sections or (section and section not in sections):
        problem(409, "Enable this software review in the JumpCloud integration first.")
    if application_id and "contracts" not in sections:
        problem(409, "Enable contract review before opening plan details.")
    section = section or sections[0]
    org = settings.get("org_id", "").lower()
    connector = CONNECTORS["jumpcloud"]
    if not org or connector.organization_id(settings) != org:
        problem(409, "Verify the JumpCloud organization before reviewing software.")
    jumpcloud_scope.require_inventory_scope(db, integration_id, org)
    limit = settings.get("fleet_request_limit", 100)
    requests = 0
    exhausted = False
    checked = utcnow()

    def count():
        nonlocal requests, exhausted
        if requests >= limit:
            exhausted = True
            raise ValueError("Software request limit reached")
        requests += 1

    try:
        with connector._http() as client:
            def get(path, params=None):
                return get_with_retry(client, path, params=params, headers=connector._headers(settings),
                                      before_attempt=count)

            saas = SaaS(get)
            if application_id:
                result = _plans(db, saas, application_id, checked.date())
            elif section == "installed":
                result = fetch_installs(get, settings["software_titles"])
                _local_matches(db, feed.id, section, result["rows"])
                result["devices"] = len({r["system_id"] for r in result["rows"] if r["platform"]})
                result["rows"].sort(key=lambda row: (row["title"].casefold(), row["system_id"]))
                result["partial"] = any(v not in ("ok", "not_applicable")
                                        for v in result["sources"].values())
            elif section == "applications":
                result = {"rows": saas.applications()}
                _local_matches(db, feed.id, section, result["rows"])
            else:
                result = contract_report(saas.contracts(), checked.date())
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 402, 403):
            problem(403, "JumpCloud denied this read. Check subscription and read permissions.")
        if code == 429:
            problem(503, "JumpCloud rate limit reached. Retry later.")
        if code == 404:
            problem(404, "JumpCloud could not find this application or feature.")
        problem(502, "JumpCloud could not complete the software report.")
    except (httpx.RequestError, ValueError):
        if exhausted:
            problem(503, "Request limit reached. Increase the integration request limit and retry.")
        problem(502, "Incomplete or invalid software data. No totals were calculated.")
    jumpcloud_scope.require_single_feed(db, feed)
    jumpcloud_scope.require_inventory_scope(db, integration_id, org)
    return {"section": section, "sections": sections, "requests": requests,
            "checked_at": checked, **result}
