"""Helpers turning HTML form submissions into validated pydantic payloads."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData


async def parsed_form(request: Request) -> AsyncIterator[FormData]:
    """Parse on the event loop, then let sync routes run in FastAPI's worker pool."""
    async with request.form() as form:
        yield form


ParsedForm = Annotated[FormData, Depends(parsed_form)]


def form_to_dict(
    form: FormData,
    *,
    drop_empty: bool,
    checkboxes: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
) -> dict:
    """Flatten a form into a dict of stripped strings.

    ``drop_empty=True`` (create forms) omits blank fields so schema defaults apply;
    ``drop_empty=False`` (edit forms) maps blanks to ``None`` so fields can be cleared.
    Checkbox fields are always coerced to a bool from their presence in the form.
    """
    data: dict = {}
    for key in form:
        if key in exclude or key in checkboxes:
            continue
        value = form[key]
        if not isinstance(value, str):
            continue  # file uploads are handled separately by their routes
        value = value.strip()
        if value:
            data[key] = value
        elif not drop_empty:
            data[key] = None
    for box in checkboxes:
        data[box] = box in form
    return data


def validate[T: BaseModel](schema: type[T], data: dict) -> tuple[T | None, dict[str, str]]:
    """Validate ``data`` against ``schema``; returns (payload, {}) or (None, field errors)."""
    try:
        return schema(**data), {}
    except ValidationError as exc:
        errors: dict[str, str] = {}
        for err in exc.errors():
            field = str(err["loc"][0]) if err["loc"] else "__all__"
            errors.setdefault(field, err["msg"])
        return None, errors
