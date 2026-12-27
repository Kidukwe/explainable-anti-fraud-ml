"""Единый формат ошибок API без раскрытия исходных данных и внутренних исключений."""

import logging
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from backend.schemas import ErrorDetail, ErrorResponse, FieldError

logger = logging.getLogger(__name__)


def request_id(request: Request) -> str:
    identifier = getattr(request.state, "request_id", None)
    if identifier is None:
        identifier = str(uuid4())
        request.state.request_id = identifier
    return identifier


def error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    details: list[FieldError] | None = None,
) -> JSONResponse:
    logger.warning(
        "API error request_id=%s status=%s code=%s", request_id(request), status_code, code
    )
    body = ErrorResponse(
        request_id=request_id(request),
        error=ErrorDetail(code=code, message=message, details=details),
    )
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        headers={"X-Request-ID": body.request_id, "Cache-Control": "no-store"},
    )


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    messages = {
        "missing": ("required", "Обязательное поле отсутствует"),
        "string_type": ("invalid_type", "Ожидается строка"),
        "string_too_short": ("empty", "Поле не может быть пустым"),
        "extra_forbidden": ("extra_forbidden", "Лишнее поле запрещено"),
        "json_invalid": ("invalid_json", "Некорректный JSON"),
    }
    details = []
    for error in exc.errors():
        location = error.get("loc", ())
        # Never echo arbitrary JSON keys or rejected values into the response.
        if location[:2] == ("body", "operation_id"):
            field = "operation_id"
        elif location[:1] == ("query",) and location[1:2] in (("limit",), ("offset",)):
            field = str(location[1])
        else:
            field = "body" if location[:1] == ("body",) else "request"
        code, message = messages.get(error["type"], ("invalid_value", "Недопустимое значение"))
        if code == "required" and field == "operation_id":
            message = "Укажите ID операции"
        details.append(FieldError(field=field, code=code, message=message))
    return error_response(
        request,
        status_code=422,
        code="validation_error",
        message="Некорректный запрос",
        details=details,
    )


async def internal_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error(
        "Unhandled API error request_id=%s type=%s", request_id(request), type(exc).__name__
    )
    return error_response(
        request,
        status_code=500,
        code="internal_error",
        message="Не удалось выполнить запрос",
    )


async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return error_response(
        request,
        status_code=exc.status_code,
        code="invalid_request" if exc.status_code == 400 else "http_error",
        message="Некорректный запрос" if exc.status_code == 400 else "HTTP-запрос не выполнен",
    )
