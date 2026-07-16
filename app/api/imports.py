from typing import Annotated

from fastapi import APIRouter, File, UploadFile
from fastapi.responses import JSONResponse, Response

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.errors import _problem_response
from app.services import imports as service

router = APIRouter()


@router.get("/import/{entity}/template.csv")
def import_template(entity: str, actor: CurrentActor) -> Response:
    content = service.template_csv(entity)  # 404s for unknown entities
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{entity}_template.csv"'},
    )


@router.post("/import/{entity}", response_model=None)
def import_csv(
    entity: str,
    db: DbSession,
    actor: AdminActor,
    file: Annotated[UploadFile, File()],
) -> JSONResponse | dict:
    service.get_spec(entity)  # 404s for unknown entities
    rows, errors = service.parse_and_validate(db, entity, file.file.read())
    if errors:
        return _problem_response(
            422, "CSV validation failed; nothing was imported.", extra={"errors": errors}
        )
    created = service.import_rows(db, entity, rows, actor)
    return {"created": created}
