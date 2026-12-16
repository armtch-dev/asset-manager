from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import RedirectResponse, Response

from app.models import Company, Vendor
from app.schemas.licenses import LicenseCreate, LicenseUpdate
from app.services import attachments as attachments_service
from app.services import integrations, lookups
from app.services import licenses as service
from app.web import templates
from app.web.deps import DbSession, WebAdmin, WebUser, actor_for
from app.web.forms import ParsedForm, form_to_dict, validate

router = APIRouter(prefix="/licenses")

PER_PAGE = 25

_FORM_FIELDS = (
    "software_name", "company_id", "provider_id", "billing_cycle", "license_model",
    "seat_count", "cost_per_user", "total_cost", "currency", "renewal_date", "status", "notes",
)


@router.get("")
def licenses_list(
    request: Request,
    db: DbSession,
    user: WebUser,
    q: str = "",
    billing_cycle: str = "",
    renewals_due: bool = False,
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    items, total = service.list_licenses(
        db, q=q or None, billing_cycle=billing_cycle or None, renewals_due=renewals_due,
        page=page, per_page=PER_PAGE
    )
    context = {
        "user": user,
        "active_nav": "licenses",
        "software_feed": integrations.software_feed(db) if user.role == "admin" and not request.headers.get("HX-Request") else None,
        "licenses": items,
        "total": total,
        "page": page,
        "per_page": PER_PAGE,
        "q": q,
        "billing_cycle": billing_cycle,
        "renewals_due": renewals_due,
        "base_qs": urlencode(
            {k: v for k, v in {"q": q, "billing_cycle": billing_cycle,
                               "renewals_due": "true" if renewals_due else ""}.items() if v}
        ),
    }
    template = (
        "partials/licenses_table.html"
        if request.headers.get("HX-Request")
        else "licenses_list.html"
    )
    return templates.TemplateResponse(
        request, template, context,
        headers={"HX-Push-Url": f"/licenses?{context['base_qs']}&page={page}"}
        if request.headers.get("HX-Request") else {},
    )


def _select_options(db: DbSession) -> dict:
    return {
        "companies": lookups.list_items(db, Company),
        "vendors": lookups.list_items(db, Vendor),
    }


def _form_page(
    request: Request,
    db: DbSession,
    user,
    *,
    license=None,
    values: dict | None = None,
    errors: dict | None = None,
    status_code: int = 200,
) -> Response:
    if values is None:
        values = (
            {field: getattr(license, field) for field in _FORM_FIELDS}
            if license is not None
            else {}
        )
    saved_total = None
    if license is not None and service.has_manual_total(license):
        saved_total = {
            "cost": float(license.cost_per_user) if license.cost_per_user is not None else None,
            "seats": license.seat_count,
            "amount": str(license.total_cost),
        }
    return templates.TemplateResponse(
        request,
        "license_form.html",
        {
            "user": user,
            "active_nav": "licenses",
            "license": license,
            "values": values,
            "saved_total": saved_total,
            "errors": errors or {},
            **_select_options(db),
        },
        status_code=status_code,
    )


def _billing_form(form: ParsedForm, *, license=None) -> dict:
    default = license.license_model if license is not None else "per_license"
    per_user = form.get("license_model", default) == "per_user"
    inactive = ("total_cost",) if per_user else ("cost_per_user", "seat_count")
    data = form_to_dict(form, drop_empty=license is None, exclude=inactive)
    if data.get("currency"):
        data["currency"] = data["currency"].upper()
    return data


def _billing_error(exc: HTTPException) -> dict[str, str]:
    field, _, message = str(exc.detail).partition(": ")
    if field in _FORM_FIELDS and message:
        return {field: message}
    return {"__all__": str(exc.detail)}


@router.get("/new")
def license_new(request: Request, db: DbSession, user: WebAdmin) -> Response:
    return _form_page(request, db, user)


@router.post("/new")
def license_create(request: Request, db: DbSession, user: WebAdmin, form: ParsedForm) -> Response:
    data = _billing_form(form)
    payload, errors = validate(LicenseCreate, data)
    if payload is None:
        return _form_page(request, db, user, values=data, errors=errors, status_code=422)
    try:
        license = service.create_license(db, payload, actor_for(user))
    except HTTPException as exc:
        return _form_page(request, db, user, values=data,
                          errors=_billing_error(exc), status_code=exc.status_code)
    return RedirectResponse(f"/licenses/{license.id}", status_code=303)


def _files_context(db: DbSession, license_id: int, *, error: str | None = None) -> dict:
    items = attachments_service.list_for_entity(db, "license", license_id)
    agreement = next((a for a in items if a.doc_type == "agreement"), None)
    invoices = [a for a in items if a.doc_type != "agreement"]
    return {"agreement": agreement, "invoices": invoices, "files_error": error}


@router.get("/{license_id}")
def license_detail(request: Request, db: DbSession, user: WebUser, license_id: int) -> Response:
    license = service.get_license(db, license_id)
    return templates.TemplateResponse(
        request,
        "license_detail.html",
        {
            "user": user,
            "active_nav": "licenses",
            "license": license,
            "manual_total": service.has_manual_total(license),
            **_files_context(db, license_id),
        },
    )


@router.get("/{license_id}/edit")
def license_edit(request: Request, db: DbSession, user: WebAdmin, license_id: int) -> Response:
    license = service.get_license(db, license_id)
    return _form_page(request, db, user, license=license)


@router.post("/{license_id}/edit")
def license_update(
    request: Request, db: DbSession, user: WebAdmin, license_id: int, form: ParsedForm
) -> Response:
    license = service.get_license(db, license_id)
    data = _billing_form(form, license=license)
    payload, errors = validate(LicenseUpdate, data)
    if payload is None:
        return _form_page(request, db, user, license=license, values=data, errors=errors,
                          status_code=422)
    try:
        service.update_license(db, license_id, payload, actor_for(user))
    except HTTPException as exc:
        return _form_page(request, db, user, license=license, values=data,
                          errors=_billing_error(exc), status_code=exc.status_code)
    return RedirectResponse(f"/licenses/{license_id}", status_code=303)


@router.post("/{license_id}/delete")
def license_delete(request: Request, db: DbSession, user: WebAdmin, license_id: int) -> Response:
    service.soft_delete_license(db, license_id, actor_for(user))
    return RedirectResponse("/licenses", status_code=303)


@router.post("/{license_id}/attachments")
def license_attachment_upload(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    license_id: int,
    file: Annotated[UploadFile, File()],
    doc_type: Annotated[str, Form()] = "invoice",
) -> Response:
    license = service.get_license(db, license_id)
    error = None
    status_code = 200
    try:
        attachments_service.create_attachment(db, "license", license_id, file, doc_type,
                                              actor_for(user))
    except HTTPException as exc:
        error, status_code = str(exc.detail), exc.status_code
    context = {"user": user, "license": license, **_files_context(db, license_id, error=error)}
    return templates.TemplateResponse(
        request, "partials/license_files.html", context, status_code=status_code
    )


@router.post("/{license_id}/attachments/{attachment_id}/delete")
def license_attachment_delete(
    request: Request, db: DbSession, user: WebAdmin, license_id: int, attachment_id: int
) -> Response:
    license = service.get_license(db, license_id)
    error = None
    status_code = 200
    try:
        attachment = attachments_service.get_attachment(db, attachment_id)
        if attachment.entity_type != "license" or attachment.entity_id != license_id:
            raise HTTPException(status_code=404,
                                detail="Attachment does not belong to this license.")
        attachments_service.delete_attachment(db, attachment_id, actor_for(user))
    except HTTPException as exc:
        error, status_code = str(exc.detail), exc.status_code
    context = {"user": user, "license": license, **_files_context(db, license_id, error=error)}
    return templates.TemplateResponse(
        request, "partials/license_files.html", context, status_code=status_code
    )
