"""Lost/stolen device reports filed from the public QR tag pages.

A report is durable history: the public page adds a row (status ``open``) next to
the ``custom_fields.stolen_report`` flag that drives the asset-detail banner, and
an admin dismissal closes the row rather than deleting it. Re-reporting a device
after a dismissal therefore appends a second row instead of resurrecting the
first, which is what the admin Reports tab lists.
"""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.errors import problem
from app.models import Asset, StolenReport, utcnow
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

#: custom_fields key set by the public QR report page (app.web.public).
STOLEN_FLAG = "stolen_report"
#: Admin follow-up notes are free text but bounded; longer input is truncated.
NOTES_MAX_LENGTH = 5000


def create_report(
    db: Session,
    asset: Asset,
    *,
    reported_at: datetime,
    name: str | None,
    email: str | None,
    phone: str | None,
) -> StolenReport:
    """Add an open report row for ``asset``.

    Deliberately does not commit — the public report flow sets the asset flag,
    writes its audit entry, and commits all of it in one transaction.
    """
    report = StolenReport(
        asset_id=asset.id,
        reported_at=reported_at,
        reporter_name=name,
        reporter_email=email,
        reporter_phone=phone,
        status="open",
    )
    db.add(report)
    return report


def list_reports(
    db: Session, *, page: int = 1, per_page: int = 25
) -> tuple[list[StolenReport], int]:
    """Paginated report listing (newest first) with the asset eager-loaded."""
    total = db.scalar(select(func.count()).select_from(StolenReport)) or 0
    stmt = (
        select(StolenReport)
        .options(selectinload(StolenReport.asset))
        .order_by(StolenReport.reported_at.desc(), StolenReport.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return list(db.scalars(stmt).all()), total


def get_report(db: Session, report_id: int) -> StolenReport:
    """One report with its asset eager-loaded; 404s when the id is unknown."""
    report = db.get(StolenReport, report_id, options=[selectinload(StolenReport.asset)])
    if report is None:
        problem(404, f"Report {report_id} not found.")
    return report


def update_report_notes(
    db: Session, report_id: int, notes: str | None, actor: Actor
) -> StolenReport:
    """Replace a report's admin follow-up notes.

    Whitespace-only input clears the field (stored as ``NULL``) and anything
    past ``NOTES_MAX_LENGTH`` is truncated rather than rejected — the textarea
    is a scratchpad, not a validated form. An unchanged value is a no-op: no
    audit entry, no commit.
    """
    report = get_report(db, report_id)
    cleaned = (notes or "").strip()[:NOTES_MAX_LENGTH] or None
    if cleaned == report.notes:
        return report
    write_audit(
        db, actor, "update", "report", report.id,
        build_diff({"notes": report.notes}, {"notes": cleaned}),
    )
    report.notes = cleaned
    db.commit()
    return report


def dismiss_report_for_asset(db: Session, asset_id: int, actor: Actor) -> None:
    """Close every open report for an asset and clear its banner flag.

    Idempotent: an asset with nothing open and no flag is left untouched (no
    audit entry, no commit). Shared by the asset-detail banner button, the admin
    Reports tab, and the API.
    """
    asset = db.get(Asset, asset_id)
    if asset is None:
        return
    open_reports = list(
        db.scalars(
            select(StolenReport).where(
                StolenReport.asset_id == asset_id, StolenReport.status == "open"
            )
        ).all()
    )
    fields = asset.custom_fields or {}
    flagged = STOLEN_FLAG in fields
    if not open_reports and not flagged:
        return

    now = utcnow()
    for report in open_reports:
        report.status = "dismissed"
        report.dismissed_at = now
        report.dismissed_by = actor.label

    if flagged:
        before = fields[STOLEN_FLAG]
        asset.custom_fields = {
            key: value for key, value in fields.items() if key != STOLEN_FLAG
        }
        write_audit(
            db, actor, "update", "asset", asset.id,
            build_diff({STOLEN_FLAG: before}, {STOLEN_FLAG: None}),
        )
    db.commit()
