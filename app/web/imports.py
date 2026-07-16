"""Web UI for CSV imports: modal with template link, file input, per-row errors."""

from typing import Annotated

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.exceptions import HTTPException
from fastapi.responses import Response

from app.services import imports as service
from app.web import templates
from app.web.deps import DbSession, WebAdmin, actor_for

router = APIRouter(prefix="/import")

# entity -> (list page url, page label)
ENTITY_PAGES = {
    "assets": ("/assets", "assets"),
    "people": ("/people", "people"),
    "licenses": ("/licenses", "software"),
}


def _modal(
    request: Request,
    user,
    entity: str,
    *,
    errors: list[dict] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "partials/import_modal.html",
        {
            "user": user,
            "entity": entity,
            "entity_label": ENTITY_PAGES[entity][1],
            "errors": errors or [],
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/{entity}")
def import_modal(request: Request, user: WebAdmin, entity: str) -> Response:
    service.get_spec(entity)  # 404s for unknown entities
    return _modal(request, user, entity)


@router.post("/{entity}")
def import_submit(
    request: Request,
    db: DbSession,
    user: WebAdmin,
    entity: str,
    file: Annotated[UploadFile, File()],
) -> Response:
    service.get_spec(entity)  # 404s for unknown entities
    try:
        rows, errors = service.parse_and_validate(db, entity, file.file.read())
        if errors:
            return _modal(request, user, entity, errors=errors, status_code=422)
        service.import_rows(db, entity, rows, actor_for(user))
    except HTTPException as exc:
        return _modal(request, user, entity, error=str(exc.detail), status_code=exc.status_code)
    return Response(status_code=200, headers={"HX-Redirect": ENTITY_PAGES[entity][0]})
