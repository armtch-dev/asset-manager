"""AI endpoints. Everything behind here requires a configured provider
(AI_ENABLED + AI_BASE_URL + AI_MODEL); otherwise every route is a 404 problem."""

from fastapi import APIRouter

from app.api.deps import AdminActor, CurrentActor, DbSession
from app.config import get_settings
from app.schemas.ai import AiTestResult, ImportAssistantRequest, ImportAssistantResponse
from app.schemas.warranty import WarrantyProposal
from app.services import ai as ai_service

router = APIRouter()


@router.post("/test", response_model=AiTestResult)
def test_ai(db: DbSession, actor: AdminActor) -> AiTestResult:
    """Admin-only connectivity probe: a trivial prompt to the configured model."""
    ok, message = ai_service.test_provider()
    return AiTestResult(ok=ok, model=get_settings().ai_model or None, message=message)


@router.post("/import-assistant", response_model=ImportAssistantResponse)
def import_assistant(
    payload: ImportAssistantRequest, db: DbSession, actor: CurrentActor
) -> ImportAssistantResponse:
    """Generate a validated asset proposal from free text (never writes).

    Any role may generate a proposal; actually creating the asset stays an
    admin action through the normal create endpoint.
    """
    proposal, warnings = ai_service.asset_import_proposal(db, payload.text, actor)
    return ImportAssistantResponse(
        proposal=proposal, warnings=warnings, model=get_settings().ai_model
    )


@router.post("/warranty-extract", response_model=WarrantyProposal)
def warranty_extract(
    payload: ImportAssistantRequest, db: DbSession, actor: CurrentActor
) -> WarrantyProposal:
    """Extract purchase/warranty dates from pasted vendor text (never writes)."""
    return WarrantyProposal.model_validate(ai_service.warranty_extract(payload.text))
