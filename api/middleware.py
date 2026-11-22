"""
Django answers some API requests itself, before ninja runs: a URL that matches nothing is an
HTML 404, and a wrong method is a plain-text 405. This turns them into the API's JSON errors
(api.errors) for paths under /api/. Everything ninja handles already is JSON and passes through.
"""

from inspect import iscoroutinefunction

from django.utils.decorators import sync_and_async_middleware

from api.errors import error_response

PREFIX = "/api/"
FIXED = {404: ("not_found", "Not found."), 405: ("method_not_allowed", "That method isn't allowed here.")}


def convert(request, response):
    if request.path.startswith(PREFIX) and response.status_code in FIXED and not response.headers.get("Content-Type", "").startswith("application/json"):
        code, message = FIXED[response.status_code]
        converted = error_response(response.status_code, code, message)
        if "Allow" in response.headers:
            converted["Allow"] = response.headers["Allow"]
        return converted
    return response


@sync_and_async_middleware
def ApiErrorMiddleware(get_response):
    if iscoroutinefunction(get_response):

        async def middleware(request):
            return convert(request, await get_response(request))

    else:

        def middleware(request):
            return convert(request, get_response(request))

    return middleware
