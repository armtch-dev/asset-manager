from pydantic import BaseModel, Field


class AiTestResult(BaseModel):
    ok: bool
    model: str | None = None
    message: str


class ImportAssistantRequest(BaseModel):
    text: str = Field(min_length=1)


class ImportAssistantResponse(BaseModel):
    proposal: dict
    warnings: list[str]
    model: str
