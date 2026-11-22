"""
The API's one error format, for every failure, whoever raised it:

    {"error": {"code": "not_in_channel", "message": "…", …extra data}}

`code` is stable (agents branch on it), `message` is for people. Services raise
`chat.services.errors.ServiceError` subclasses and the handlers here turn them into responses,
so routers don't catch anything. `install(api)` registers the handlers on the NinjaAPI;
`api.middleware.ApiErrorMiddleware` covers what Django answers before ninja runs (unknown URLs
and wrong methods).
"""

import logging

from chat.services.errors import ServiceError
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, JsonResponse
from ninja.errors import AuthenticationError, HttpError
from ninja.errors import ValidationError as NinjaValidationError

logger = logging.getLogger("tether.api")

# Codes for plain statuses raised as ninja `HttpError(status, message)`.
STATUS_CODES = {
    400: "invalid",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    429: "rate_limited",
}


class RateLimited(Exception):
    """Raised by `api.ratelimit`. `retry_after` is in whole seconds."""

    def __init__(self, retry_after: int):
        super().__init__(retry_after)
        self.retry_after = retry_after


def error_response(status: int, code: str, message: str, headers: dict | None = None, **data) -> JsonResponse:
    response = JsonResponse({"error": {"code": code, "message": message, **data}}, status=status)
    for name, value in (headers or {}).items():
        response[name] = value
    return response


def field_name(loc) -> str:
    """"body.payload.title" -> "title": where the problem is, without ninja's parameter names."""
    loc = [str(part) for part in loc]
    return ".".join(loc[2:] if loc[:1] == ["body"] else loc[1:])


def install(api) -> None:
    """Register the handlers on a NinjaAPI."""

    @api.exception_handler(ServiceError)
    def service_error(request: HttpRequest, exc: ServiceError):
        return error_response(exc.status, exc.code, exc.message, **exc.data)

    @api.exception_handler(AuthenticationError)
    def unauthorized(request: HttpRequest, exc: AuthenticationError):
        return error_response(401, "unauthorized", "Missing or invalid token. Send `Authorization: Bearer <token>`.", {"WWW-Authenticate": "Bearer"})

    @api.exception_handler(HttpError)
    def http_error(request: HttpRequest, exc: HttpError):
        return error_response(exc.status_code, STATUS_CODES.get(exc.status_code, "error"), str(exc))

    @api.exception_handler(Http404)
    def not_found(request: HttpRequest, exc: Http404):
        return error_response(404, "not_found", "Not found.")

    @api.exception_handler(PermissionDenied)
    def forbidden(request: HttpRequest, exc: PermissionDenied):
        return error_response(403, "forbidden", "You can't do that.")

    @api.exception_handler(NinjaValidationError)
    def invalid(request: HttpRequest, exc: NinjaValidationError):
        details = [{"field": field_name(e.get("loc", [])), "message": e.get("msg", "")} for e in exc.errors]
        return error_response(400, "invalid", "The request is invalid.", details=details)

    @api.exception_handler(RateLimited)
    def rate_limited(request: HttpRequest, exc: RateLimited):
        return error_response(
            429, "rate_limited", f"Too many requests. Retry in {exc.retry_after}s.", {"Retry-After": str(exc.retry_after)}, retry_after=exc.retry_after
        )

    @api.exception_handler(Exception)
    def server_error(request: HttpRequest, exc: Exception):
        logger.exception("Unhandled error in the API", exc_info=exc)
        return error_response(500, "server_error", "Something went wrong on our side.")
