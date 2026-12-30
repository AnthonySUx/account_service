"""Sanitized API error envelopes."""

import logging
from http import HTTPStatus

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)


class APIError(Exception):
    def __init__(self, status_code: int, code: str, detail: str = "", **params):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.params = params


def error_response(error: APIError) -> JSONResponse:
    headers = {}
    if error.status_code == 429:
        headers["Retry-After"] = str(error.params["retry_after"])
    return JSONResponse(
        {"code": error.code, "params": error.params, "detail": error.detail},
        status_code=error.status_code,
        headers=headers,
    )


async def api_error_handler(_request: Request, error: APIError) -> JSONResponse:
    return error_response(error)


async def http_error_handler(_request: Request, error: HTTPException) -> JSONResponse:
    status = HTTPStatus(error.status_code)
    response = error_response(APIError(status, status.name.lower(), status.phrase))
    response.headers.update(error.headers or {})
    return response


async def request_validation_error_handler(
    _request: Request, _error: RequestValidationError,
) -> JSONResponse:
    # Unknown field names can themselves contain secrets from the request.
    return error_response(APIError(422, "validation_error", "Invalid request"))
