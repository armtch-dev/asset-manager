import io
from collections.abc import Callable
from decimal import Decimal
from typing import Annotated
from urllib.parse import urlencode

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse, Response
from qrcode.image.styles.moduledrawers import svg as svg_drawers
from qrcode.image.styles.moduledrawers.base import QRModuleDrawer
from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.config import get_settings
from app.constants import SOURCES
from app.errors import problem
from app.models import Category, Company, Location, Person, Vendor
from app.schemas.assets import AssetCreate, AssetUpdate
from app.schemas.warranty import WarrantyApply
from app.services import ai as ai_service
from app.services import assets as service
from app.services import attachments as attachments_service
from app.services import branding, lookups, reports
from app.services import warranty as warranty_service
from app.services.export import ASSET_TABLE_COLUMNS, default_visibility
from app.services.sync import provider_label
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for
from app.web.forms import form_to_dict, validate

router = APIRouter(prefix="/assets")

#: Form values the Detach/Re-attach control can submit for its boolean.
_TRUTHY_FORM_VALUES = ("true", "1", "on", "yes")


class _InvertedSvgPathImage(qrcode.image.svg.SvgPathImage):
    """SvgPathImage whose single ``<path>`` is white instead of black.

    Inverted labels print white modules on a black card, so only the fill in
    ``QR_PATH_STYLE`` changes — subclassing keeps that a one-key override
    instead of a string rewrite of the factory's output.
    """
    # A deliberate class-level override of the parent's dict, not a mutable
    # default for instances of this class.
    QR_PATH_STYLE = {**qrcode.image.svg.SvgPathImage.QR_PATH_STYLE, "fill": "#ffffff"}  # noqa: RUF012


#: Label dot styles -> a factory for the qrcode module drawer that renders them
#: (None = the factory default, SvgPathSquareDrawer). Drawers are built per
#: render because ``initialize()`` stores per-image state on the instance, so a
#: shared one would race between concurrent label requests.
#:
#: "gapped" instantiates the drawer directly rather than using the library's
#: "gapped-square" alias: that alias passes ``Decimal(0.8)`` (built from a
#: binary float), which makes every coordinate a 20-digit decimal and blows the
#: inline SVG up from ~10 KB to ~52 KB. ``Decimal("0.8")`` is the same geometry,
#: exactly represented.
DOT_DRAWERS: dict[str, Callable[[], QRModuleDrawer] | None] = {
    "square": None,
    "gapped": lambda: svg_drawers.SvgPathSquareDrawer(size_ratio=Decimal("0.8")),
    "circle": svg_drawers.SvgPathCircleDrawer,
}
DOT_STYLES = (("square", "Square"), ("gapped", "Gapped"), ("circle", "Circles"))
DEFAULT_DOT_STYLE = "square"


def _qr_svg(data: str, *, dots: str = DEFAULT_DOT_STYLE, invert: bool = False) -> str:
    """Render ``data`` as a crisp, path-based QR SVG for inline embedding.

    SvgPathImage keeps the label sharp at any print size; the XML prologue is
    stripped so the ``<svg>`` can be dropped straight into an HTML document.
    ``dots`` picks the module drawer (see DOT_DRAWERS) and ``invert`` swaps the
    modules to white for the black-card variant.

    Error correction is H (~30% recovery) regardless of styling: the label may
    carry an admin-uploaded centre logo (app/services/branding.py), and the
    overlay tile covers ~4% of the code's area — well inside H's budget. The
    budget is kept even when no logo is uploaded, so adding one later never
    invalidates labels already printed from the same data. The quiet zone is 3
    modules to keep small prints scannable.
    """
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=20, border=3
    )
    qr.add_data(data)
    factory = _InvertedSvgPathImage if invert else qrcode.image.svg.SvgPathImage
    build_drawer = DOT_DRAWERS.get(dots, None)
    img = qr.make_image(
        image_factory=factory,
        module_drawer=build_drawer() if build_drawer is not None else None,
    )
    buffer = io.BytesIO()
    img.save(buffer)
    svg = buffer.getvalue().decode()
    start = svg.find("<svg")
    return svg[start:] if start != -1 else svg

PER_PAGE = 25
PER_PAGE_CHOICES = (25, 50, 100)
PER_PAGE_MAX = 100
TABS = ("history", "attachments", "system", "notes")
ASSET_DOC_TYPES = attachments_service.DOC_TYPES["asset"]

_FORM_FIELDS = (
    "asset_tag", "serial_number", "name", "category_id", "status", "condition",
    "brand", "model", "purchase_date", "cost", "currency", "warranty_expires",
    "end_of_life_date", "vendor_id", "location_id", "company_id", "notes",
)

#: Every render of the assets table (full page, filter swap, bulk-action swap)
#: needs the column catalog: the template loops it for the <th>/<td> cells and
#: the Columns menu, and the export whitelist is the same list
#: (app/services/export.py ASSET_TABLE_COLUMNS).
_COLUMN_CONTEXT = {
    "columns": ASSET_TABLE_COLUMNS,
    "column_defaults": default_visibility(ASSET_TABLE_COLUMNS),
}


def _select_options(db: DbSession) -> dict:
    return {
        "categories": lookups.list_items(db, Category),
        "vendors": lookups.list_items(db, Vendor),
        "locations": lookups.list_items(db, Location),
        "companies": lookups.list_items(db, Company),
    }


def _query_string(**params) -> str:
    return urlencode({key: value for key, value in params.items() if value not in (None, "")})


def _int_or_none(value: str) -> int | None:
    """Tolerate the empty string a select's "All ___" option submits."""
    return int(value) if value.isdigit() else None


def _clamped_per_page(value: str) -> int:
    if value.isdigit():
        parsed = int(value)
        if parsed > 0:
            return min(parsed, PER_PAGE_MAX)
    return PER_PAGE


@router.get("")
def assets_list(
    request: Request,
    db: DbSession,
    user: WebUser,
    q: str = "",
    status: str = "",
    category_id: str = "",  # "" when the "All categories" option is selected
    location_id: str = "",
    company_id: str = "",
    condition: str = "",
    source: str = "",
    brand: str = "",
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: str = "",
) -> Response:
    category_filter = _int_or_none(category_id)
    location_filter = _int_or_none(location_id)
    company_filter = _int_or_none(company_id)
    per_page_value = _clamped_per_page(per_page)
    items, total = service.list_assets(
        db,
        q=q or None,
        status=status or None,
        category_id=category_filter,
        location_id=location_filter,
        company_id=company_filter,
        condition=condition or None,
        source=source or None,
        brand=brand or None,
        page=page,
        per_page=per_page_value,
    )
    context = {
        "user": user,
        "active_nav": "assets",
        "assets": items,
        "total": total,
        "page": page,
        "per_page": per_page_value,
        "per_page_choices": PER_PAGE_CHOICES,
        "q": q,
        "status": status,
        "category_id": category_filter,
        "location_id": location_filter,
        "company_id": company_filter,
        "condition": condition,
        "source": source,
        "brand": brand,
        "base_qs": _query_string(
            q=q,
            status=status,
            category_id=category_filter,
            location_id=location_filter,
            company_id=company_filter,
            condition=condition,
            source=source,
            brand=brand,
            per_page=per_page_value,
        ),
        "sources": SOURCES,
        "people": _active_people(db),
        **_COLUMN_CONTEXT,
        **_select_options(db),
    }
    template = (
        "partials/assets_table.html" if request.headers.get("HX-Request") else "assets_list.html"
    )
    return templates.TemplateResponse(request, template, context)


def _bulk_table_context(db: DbSession, user) -> dict:
    """Fresh, unfiltered page-1 listing used to re-render the table after a bulk action.
    Selection is client-side and intentionally reset by the swap."""
    items, total = service.list_assets(db, page=1, per_page=PER_PAGE)
    return {
        "user": user,
        "active_nav": "assets",
        "assets": items,
        "total": total,
        "page": 1,
        "per_page": PER_PAGE,
        "per_page_choices": PER_PAGE_CHOICES,
        "q": "",
        "status": "",
        "category_id": None,
        "location_id": None,
        "company_id": None,
        "condition": "",
        "source": "",
        "brand": "",
        "base_qs": "",
        "sources": SOURCES,
        "people": _active_people(db),
        "bulk_cleared": True,
        **_COLUMN_CONTEXT,
        **_select_options(db),
    }


def _bulk_ids(form) -> list[int]:
    return [int(v) for v in form.getlist("ids") if v.lstrip("-").isdigit()]


def _bulk_error(request: Request, exc: HTTPException) -> Response:
    """Render the blocking message into the banner region without swapping the table,
    so the current selection is preserved on error."""
    return templates.TemplateResponse(
        request,
        "partials/alert.html",
        {"message": str(exc.detail)},
        status_code=exc.status_code,
        headers={"HX-Retarget": "#bulk-banner", "HX-Reswap": "innerHTML"},
    )


@router.post("/bulk")
async def assets_bulk_update(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    ids = _bulk_ids(form)
    try:
        service.bulk_update(
            db,
            ids,
            actor_for(user),
            status=form.get("status") or None,
            category_id=_int_or_none(form.get("category_id", "")),
            location_id=_int_or_none(form.get("location_id", "")),
            company_id=_int_or_none(form.get("company_id", "")),
            condition=form.get("condition") or None,
        )
    except HTTPException as exc:
        return _bulk_error(request, exc)
    return templates.TemplateResponse(
        request, "partials/assets_table.html", _bulk_table_context(db, user)
    )


@router.post("/bulk-delete")
async def assets_bulk_delete(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    try:
        service.bulk_soft_delete(db, _bulk_ids(form), actor_for(user))
    except HTTPException as exc:
        return _bulk_error(request, exc)
    return templates.TemplateResponse(
        request, "partials/assets_table.html", _bulk_table_context(db, user)
    )


@router.post("/bulk-assign")
async def assets_bulk_assign(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    ids = _bulk_ids(form)
    person_id = _int_or_none(form.get("person_id", ""))
    if person_id is None:
        return _bulk_error(
            request,
            HTTPException(400, "Choose a person to assign the selected assets to."),
        )
    try:
        result = service.bulk_assign(db, ids, person_id, actor_for(user))
    except HTTPException as exc:
        return _bulk_error(request, exc)
    person = db.get(Person, person_id)
    count = result["assigned"]
    context = _bulk_table_context(db, user)
    context["bulk_message"] = (
        f"{count} asset{'' if count == 1 else 's'} assigned to {person.full_name}."
    )
    return templates.TemplateResponse(request, "partials/assets_table.html", context)


def _form_page(
    request: Request,
    db: DbSession,
    user,
    *,
    asset=None,
    values: dict | None = None,
    errors: dict | None = None,
    warnings: list[str] | None = None,
    status_code: int = 200,
) -> Response:
    if values is None:
        values = (
            {field: getattr(asset, field) for field in _FORM_FIELDS} if asset is not None else {}
        )
    return templates.TemplateResponse(
        request,
        "asset_form.html",
        {
            "user": user,
            "active_nav": "assets",
            "asset": asset,
            "values": values,
            "errors": errors or {},
            "warnings": warnings or [],
            **_select_options(db),
        },
        status_code=status_code,
    )


# --- AI import helper -------------------------------------------------------------


def _ai_modal(
    request: Request, user, *, error: str | None = None, status_code: int = 200
) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/ai_import_modal.html",
        {"user": user, "error": error, "ai_configured": ai_service.is_configured()},
        status_code=status_code,
    )


def _ai_review(
    request: Request,
    db: DbSession,
    user,
    values: dict,
    warnings: list[str],
    *,
    errors: dict | None = None,
    status_code: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/ai_import_review.html",
        {
            "user": user,
            "values": values,
            "warnings": warnings,
            "errors": errors or {},
            **_select_options(db),
        },
        status_code=status_code,
    )


@router.get("/ai-import")
def ai_import_modal(request: Request, user: WebAdmin) -> Response:
    return _ai_modal(request, user)


@router.post("/ai-import")
async def ai_import_submit(request: Request, db: DbSession, user: WebAdmin) -> Response:
    """Generate an asset proposal from pasted text and open the editable review
    form inside the modal. Nothing is saved until the review form is submitted
    through its own save endpoint (normal create validation, audit, webhooks)."""
    form = await request.form()
    text = str(form.get("text", "")).strip()
    if not text:
        return _ai_modal(request, user, error="Paste some text first.", status_code=422)
    try:
        proposal, warnings = ai_service.asset_import_proposal(db, text, actor_for(user))
    except HTTPException as exc:
        return _ai_modal(request, user, error=str(exc.detail), status_code=exc.status_code)
    if not proposal:
        return _ai_modal(
            request,
            user,
            error="No asset fields could be extracted from that text. "
                  "Try pasting more context (brand, model, serial, dates).",
            status_code=422,
        )
    return _ai_review(request, db, user, proposal, warnings)


@router.post("/ai-import/save")
async def ai_import_save(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    data = form_to_dict(form, drop_empty=True)
    payload, errors = validate(AssetCreate, data)
    if payload is None:
        return _ai_review(request, db, user, data, [], errors=errors, status_code=422)
    try:
        asset = service.create_asset(db, payload, actor_for(user))
    except HTTPException as exc:
        return _ai_review(
            request, db, user, data, [],
            errors={"__all__": str(exc.detail)}, status_code=exc.status_code,
        )
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset.id}"})


@router.get("/new")
def asset_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _form_page(request, db, user)


@router.post("/new")
async def asset_create(request: Request, db: DbSession, user: WebAdmin) -> Response:
    form = await request.form()
    data = form_to_dict(form, drop_empty=True)
    payload, errors = validate(AssetCreate, data)
    if payload is None:
        return _form_page(request, db, user, values=data, errors=errors, status_code=422)
    try:
        asset = service.create_asset(db, payload, actor_for(user))
    except HTTPException as exc:
        errors = {"__all__": str(exc.detail)}
        return _form_page(request, db, user, values=data, errors=errors,
                          status_code=exc.status_code)
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


# Declared before "/{asset_id}" so the literal path wins the match.
@router.get("/label-logo.svg")
def label_logo(user: WebUser) -> Response:
    """Serve the admin-uploaded label logo to the (authenticated) label page.

    Not admin-gated: viewers see asset pages, and the label page pulls this with
    ``<img src>``. The upload path already rejects scriptable SVG
    (app/services/branding.py); the CSP here is the belt to that braces — an
    SVG opened directly in a tab can execute script, so this response declares
    that it may load nothing at all.
    """
    svg = branding.load_logo()
    if svg is None:
        problem(404, "No label logo has been uploaded.")
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/{asset_id}")
def asset_detail(request: Request, db: DbSession, user: WebUser, asset_id: int) -> Response:
    asset = service.get_asset(db, asset_id)
    return templates.TemplateResponse(
        request,
        "asset_detail.html",
        {
            "user": user,
            "active_nav": "assets",
            "asset": asset,
            # Only meaningful for connector-synced assets; the template hides the
            # assignment-sync control entirely when the source is "manual".
            "provider_label": provider_label(asset.source),
            **_history_context(db, asset_id, asset=asset),
        },
    )


#: Label sizes -> picker label (full W×H so the print dialog can be matched).
#: Both target NIIMBOT M2/M3 thermal-transfer rolls: "standard" is the 40×20mm
#: card (18mm QR beside the tag + org, no centre logo); "large" is 50×30mm
#: with a 24mm QR that has room for the centre logo.
LABEL_SIZES = (("standard", "Standard · 40×20mm"), ("large", "Large · 50×30mm"))
DEFAULT_LABEL_SIZE = LABEL_SIZES[0][0]


def _label_href(asset_id: int, dots: str, invert: bool, size: str) -> str:
    """A label URL carrying the given style — the controls are plain links, so
    what the screen shows is exactly what the print job renders (no JS)."""
    params = {"dots": dots}
    if invert:
        params["invert"] = "1"
    if size != DEFAULT_LABEL_SIZE:
        params["size"] = size
    return f"/assets/{asset_id}/label?{urlencode(params)}"


@router.get("/{asset_id}/label")
def asset_label(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    dots: str = DEFAULT_DOT_STYLE,
    invert: bool = False,
    size: str = DEFAULT_LABEL_SIZE,
) -> Response:
    asset = service.get_asset(db, asset_id)
    settings = get_settings()
    target_url = f"{settings.base_url.rstrip('/')}/t/{asset.asset_tag}"
    if dots not in DOT_DRAWERS:
        dots = DEFAULT_DOT_STYLE
    if size not in {key for key, _ in LABEL_SIZES}:
        size = DEFAULT_LABEL_SIZE
    return templates.TemplateResponse(
        request,
        "asset_label.html",
        {
            "asset": asset,
            "qr_svg": _qr_svg(target_url, dots=dots, invert=invert),
            "org_name": (settings.org_name or "").strip(),
            "target_url": target_url,
            "dots": dots,
            "invert": invert,
            "size": size,
            "has_logo": branding.has_logo(),
            "dot_links": [
                {"key": key, "label": label, "active": key == dots,
                 "href": _label_href(asset_id, key, invert, size)}
                for key, label in DOT_STYLES
            ],
            "size_links": [
                {"key": key, "label": label, "active": key == size,
                 "href": _label_href(asset_id, dots, invert, key)}
                for key, label in LABEL_SIZES
            ],
            "invert_href": _label_href(asset_id, dots, not invert, size),
        },
    )


@router.post("/{asset_id}/dismiss-report")
def asset_dismiss_report(
    request: Request, db: DbSession, user: WebAdmin, asset_id: int
) -> Response:
    service.get_asset(db, asset_id)  # 404s for unknown/deleted assets
    reports.dismiss_report_for_asset(db, asset_id, actor_for(user))
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


# --- Warranty lookup ---------------------------------------------------------------


@router.post("/{asset_id}/warranty/lookup")
def warranty_lookup(request: Request, db: DbSession, user: WebUser, asset_id: int) -> Response:
    """Proposal only — never writes. Renders into the system tab's #warranty-panel."""
    try:
        proposal = warranty_service.lookup_asset_warranty(db, asset_id)
    except HTTPException as exc:
        return _action_error(request, exc)
    return templates.TemplateResponse(
        request,
        "partials/warranty_proposal.html",
        {"user": user, "asset_id": asset_id, "proposal": proposal},
    )


@router.get("/{asset_id}/warranty/paste")
def warranty_paste_modal(
    request: Request, db: DbSession, user: WebUser, asset_id: int
) -> Response:
    service.get_asset(db, asset_id)  # 404s for unknown/deleted assets
    return templates.TemplateResponse(
        request,
        "partials/warranty_paste_modal.html",
        {"user": user, "asset_id": asset_id, "error": None},
    )


@router.post("/{asset_id}/warranty/paste")
async def warranty_paste_submit(
    request: Request, db: DbSession, user: WebUser, asset_id: int
) -> Response:
    """LLM date extraction from pasted vendor text; renders the same proposal card."""
    form = await request.form()
    text = str(form.get("text", "")).strip()
    if not text:
        return templates.TemplateResponse(
            request,
            "partials/warranty_paste_modal.html",
            {"user": user, "asset_id": asset_id, "error": "Paste some text first."},
            status_code=422,
        )
    try:
        proposal = ai_service.warranty_extract(text)
    except HTTPException as exc:
        return templates.TemplateResponse(
            request,
            "partials/warranty_paste_modal.html",
            {"user": user, "asset_id": asset_id, "error": str(exc.detail)},
            status_code=exc.status_code,
        )
    return templates.TemplateResponse(
        request,
        "partials/warranty_proposal.html",
        {"user": user, "asset_id": asset_id, "proposal": proposal},
    )


@router.post("/{asset_id}/warranty/apply")
async def warranty_apply_submit(
    request: Request, db: DbSession, user: WebAdmin, asset_id: int
) -> Response:
    """The explicit confirm: writes only the fields present in the form."""
    form = await request.form()
    data = form_to_dict(form, drop_empty=True)
    payload, errors = validate(WarrantyApply, data)
    if payload is None:
        return _action_error(
            request, HTTPException(422, "; ".join(
                f"{field}: {'; '.join(messages)}" for field, messages in errors.items()
            ))
        )
    try:
        warranty_service.apply_warranty(db, asset_id, payload, actor_for(user))
    except HTTPException as exc:
        return _action_error(request, exc)
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


@router.get("/{asset_id}/edit")
def asset_edit(request: Request, db: DbSession, user: WebAdmin, asset_id: int) -> Response:
    asset = service.get_asset(db, asset_id)
    return _form_page(request, db, user, asset=asset)


@router.post("/{asset_id}/edit")
async def asset_update(request: Request, db: DbSession, user: WebAdmin, asset_id: int) -> Response:
    asset = service.get_asset(db, asset_id)
    form = await request.form()
    data = form_to_dict(form, drop_empty=False)
    payload, errors = validate(AssetUpdate, data)
    if payload is None:
        return _form_page(request, db, user, asset=asset, values=data, errors=errors,
                          status_code=422)
    try:
        service.update_asset(db, asset_id, payload, actor_for(user))
    except HTTPException as exc:
        errors = {"__all__": str(exc.detail)}
        return _form_page(request, db, user, asset=asset, values=data, errors=errors,
                          status_code=exc.status_code)
    return RedirectResponse(f"/assets/{asset_id}", status_code=303)


# --- Detail tabs -----------------------------------------------------------------


def _history_context(db: DbSession, asset_id: int, *, asset=None) -> dict:
    assignments, audit = service.asset_history(db, asset_id, asset=asset)
    return {"tab": "history", "assignments": assignments, "audit": audit}


def _attachments_context(db: DbSession, asset_id: int, *, error: str | None = None) -> dict:
    items = attachments_service.list_for_entity(db, "asset", asset_id)
    return {
        "tab": "attachments",
        "attachments": items,
        "doc_types": ASSET_DOC_TYPES,
        "error": error,
    }


@router.get("/{asset_id}/tabs/{tab}")
def asset_tab(
    request: Request, db: DbSession, user: WebUser, asset_id: int, tab: str
) -> Response:
    asset = service.get_asset(db, asset_id)
    if tab not in TABS:
        tab = "history"
    context: dict = {"user": user, "asset": asset, "tab": tab}
    if tab == "history":
        context.update(_history_context(db, asset_id, asset=asset))
    elif tab == "attachments":
        context.update(_attachments_context(db, asset_id))
    return templates.TemplateResponse(request, f"partials/asset_tab_{tab}.html", context)


# --- Quick actions ---------------------------------------------------------------


def _active_people(db: DbSession) -> list[Person]:
    """Lean active-person list for the assign/bulk-assign selects.

    Only the three columns the select renders are loaded (no location eager
    load, no COUNT subquery) and the ordering matches list_people. The 1000-row
    cap bounds the DOM size of the assign modal; it matches the previous
    per_page=1000 truncation.
    """
    return list(
        db.scalars(
            select(Person)
            .options(load_only(Person.id, Person.full_name, Person.email))
            .where(Person.is_active.is_(True))
            .order_by(Person.full_name.asc())
            .limit(1000)
        ).all()
    )


@router.get("/{asset_id}/assign")
def assign_modal(
    request: Request, db: DbSession, user: WebAdmin, asset_id: int, reassign: bool = False
) -> Response:
    """The assign modal; ``?reassign=1`` renders it in reassign mode (different
    title/verb, current-holder hint, posts to ``/reassign``)."""
    asset = service.get_asset(db, asset_id)
    return templates.TemplateResponse(
        request,
        "partials/assign_modal.html",
        {"user": user, "asset": asset, "people": _active_people(db), "reassign": reassign},
    )


def _assignment_submit(
    request: Request,
    db: DbSession,
    user,
    asset_id: int,
    person_id: int | None,
    note: str,
    *,
    reassign: bool,
) -> Response:
    """Shared assign/reassign form handling: on any error re-render the modal
    (in the same mode) with the message, otherwise redirect to the detail page."""
    asset = service.get_asset(db, asset_id)
    action = service.reassign_asset if reassign else service.assign_asset
    error = None
    if person_id is None:
        error = (
            "Choose a person to reassign this asset to."
            if reassign
            else "Choose a person to assign this asset to."
        )
    else:
        try:
            action(db, asset_id, person_id, note.strip() or None, actor_for(user))
        except HTTPException as exc:
            error = str(exc.detail)
    if error is not None:
        return templates.TemplateResponse(
            request,
            "partials/assign_modal.html",
            {
                "user": user,
                "asset": asset,
                "people": _active_people(db),
                "error": error,
                "reassign": reassign,
            },
            status_code=409,
        )
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


@router.post("/{asset_id}/assign")
def assign_submit(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    person_id: Annotated[int | None, Form()] = None,
    note: Annotated[str, Form()] = "",
) -> Response:
    return _assignment_submit(
        request, db, user, asset_id, person_id, note, reassign=False
    )


@router.post("/{asset_id}/reassign")
def reassign_submit(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    person_id: Annotated[int | None, Form()] = None,
    note: Annotated[str, Form()] = "",
) -> Response:
    """Hand an assigned asset to a different person straight from the modal."""
    return _assignment_submit(
        request, db, user, asset_id, person_id, note, reassign=True
    )


def _action_error(request: Request, exc: HTTPException) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/alert.html",
        {"message": str(exc.detail)},
        status_code=exc.status_code,
    )


@router.post("/{asset_id}/return")
def return_submit(request: Request, db: DbSession, user: WebAdmin, asset_id: int) -> Response:
    try:
        service.return_asset(db, asset_id, actor_for(user))
    except HTTPException as exc:
        return _action_error(request, exc)
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


@router.post("/{asset_id}/assignment-sync")
def assignment_sync_submit(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    ignored: Annotated[str, Form()] = "false",
) -> Response:
    """Detach/Re-attach the asset's assignment from its connector binding.

    The detail page's two buttons post this with ``hx-vals`` (``"true"`` /
    ``"false"``); anything unrecognized re-attaches, the safer default.
    """
    try:
        service.set_assignment_sync_ignored(
            db, asset_id, ignored.strip().lower() in _TRUTHY_FORM_VALUES, actor_for(user)
        )
    except HTTPException as exc:
        return _action_error(request, exc)
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


@router.post("/{asset_id}/retire")
def retire_submit(request: Request, db: DbSession, user: WebAdmin, asset_id: int) -> Response:
    try:
        service.update_asset(db, asset_id, AssetUpdate(status="retired"), actor_for(user))
    except HTTPException as exc:
        return _action_error(request, exc)
    return Response(status_code=200, headers={"HX-Redirect": f"/assets/{asset_id}"})


# --- Attachments -----------------------------------------------------------------


@router.post("/{asset_id}/attachments")
def attachment_upload(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    asset_id: int,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[str, Form()] = "other",
) -> Response:
    asset = service.get_asset(db, asset_id)
    error = None
    status_code = 200
    try:
        attachments_service.create_attachment(db, "asset", asset_id, file, doc_type,
                                              actor_for(user))
    except HTTPException as exc:
        error, status_code = str(exc.detail), exc.status_code
    context = {"user": user, "asset": asset, **_attachments_context(db, asset_id, error=error)}
    return templates.TemplateResponse(
        request, "partials/asset_tab_attachments.html", context, status_code=status_code
    )


@router.post("/{asset_id}/attachments/{attachment_id}/delete")
def attachment_delete(
    request: Request, db: DbSession, user: WebAdmin, asset_id: int, attachment_id: int
) -> Response:
    asset = service.get_asset(db, asset_id)
    error = None
    status_code = 200
    try:
        attachment = attachments_service.get_attachment(db, attachment_id)
        if attachment.entity_type != "asset" or attachment.entity_id != asset_id:
            raise HTTPException(status_code=404, detail="Attachment does not belong to this asset.")
        attachments_service.delete_attachment(db, attachment_id, actor_for(user))
    except HTTPException as exc:
        error, status_code = str(exc.detail), exc.status_code
    context = {"user": user, "asset": asset, **_attachments_context(db, asset_id, error=error)}
    return templates.TemplateResponse(
        request, "partials/asset_tab_attachments.html", context, status_code=status_code
    )
