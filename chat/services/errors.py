"""
Errors that services raise instead of returning HTTP responses. The HTML views turn them into
responses with `chat.services.errors.as_response`; the agent API turns them into its JSON error
format (`{"error": {"code", "message"}}`) with the same status.

`code` is stable: agents branch on it. `message` is for people and can change.
"""

from django.http import HttpResponse


class ServiceError(Exception):
    status = 400
    default_code = "invalid"

    def __init__(self, message: str = "", *, code: str | None = None, data: dict | None = None):
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        # Extra details for the API (the current version and body on a conflict, for example).
        self.data = data or {}


class Invalid(ServiceError):
    """Bad input: 400."""


class Forbidden(ServiceError):
    """Not allowed for this member: 403. Use NotFound instead where existence shouldn't leak."""

    status = 403
    default_code = "forbidden"


class NotFound(ServiceError):
    """Missing, or hidden from this member: 404."""

    status = 404
    default_code = "not_found"


class Conflict(ServiceError):
    """Someone else changed it first (a stale version, a task claimed by someone else): 409."""

    status = 409
    default_code = "conflict"


def as_response(error: ServiceError) -> HttpResponse:
    """The plain-text response the HTML views send for a service error."""
    if isinstance(error, NotFound):
        from django.http import Http404

        raise Http404(error.message)
    return HttpResponse(error.message, status=error.status, content_type="text/plain; charset=utf-8")
