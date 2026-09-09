from http import HTTPStatus
from typing import NoReturn

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_MEDIA_TYPE = "application/problem+json"


class LoginRequiredError(Exception):
    """Raised by web-route dependencies when no valid session cookie is present."""


def problem(status: int, detail: str, headers: dict[str, str] | None = None) -> NoReturn:
    raise HTTPException(status_code=status, detail=detail, headers=headers)


def _wants_html(request: Request) -> bool:
    """Web routes render HTML error pages; the JSON API keeps problem+json."""
    return not request.url.path.startswith(("/api/", "/static/"))


def _html_error_response(request: Request, status: int, detail: str) -> Response:
    from app.web import templates  # imported lazily to avoid a circular import

    return templates.TemplateResponse(
        request,
        "error.html",
        {"status": status, "title": HTTPStatus(status).phrase, "detail": detail},
        status_code=status,
    )


def _problem_response(
    status: int,
    detail: str,
    headers: dict[str, str] | None = None,
    extra: dict | None = None,
) -> JSONResponse:
    body = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "detail": detail,
    }
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status, headers=headers, media_type=PROBLEM_MEDIA_TYPE)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LoginRequiredError)
    async def login_required_handler(request: Request, exc: LoginRequiredError) -> Response:
        if request.headers.get("HX-Request"):
            return Response(headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        if _wants_html(request):
            return _html_error_response(request, exc.status_code, str(exc.detail))
        return _problem_response(exc.status_code, str(exc.detail), headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _problem_response(
            422,
            "Request validation failed.",
            extra={"errors": jsonable_encoder([
                {key: err[key] for key in ("type", "loc", "msg")}
                for err in exc.errors()
            ])},
        )

    @app.exception_handler(FileNotFoundError)
    async def missing_file_handler(request: Request, exc: FileNotFoundError) -> Response:
        """Attachment objects whose stored file is gone (either backend) are 404s."""
        if _wants_html(request):
            return _html_error_response(request, 404, "The requested file is missing.")
        return _problem_response(404, "The requested file is missing.")
