"""RFC 7807 problem+json errors for every failure path."""

from __future__ import annotations

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.adapters.resilience import DomainError

log = structlog.get_logger()
PROBLEM = "application/problem+json"


class Problem(DomainError):
    def __init__(
        self, status: int, title: str, detail: str | None = None, type_: str = "about:blank", **extra: object
    ) -> None:
        self.status, self.title, self.detail, self.type, self.extra = status, title, detail, type_, extra


def _resp(
    request: Request,
    status: int,
    title: str,
    detail: object = None,
    type_: str = "about:blank",
    **extra: object,
) -> JSONResponse:
    body = {"type": type_, "title": title, "status": status, "instance": request.url.path}
    if detail is not None:
        body["detail"] = detail
    body.update(extra)
    return JSONResponse(body, status_code=status, media_type=PROBLEM)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def _problem(request: Request, exc: Problem) -> JSONResponse:
        return _resp(request, exc.status, exc.title, exc.detail, exc.type, **exc.extra)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        r = _resp(request, exc.status_code, str(exc.detail) if exc.detail else "HTTP error")
        if exc.headers:
            r.headers.update(exc.headers)
        return r

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return _resp(request, 422, "Validation failed", type_="/problems/validation", errors=errors)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled_error", path=request.url.path)
        return _resp(request, 500, "Internal server error")
