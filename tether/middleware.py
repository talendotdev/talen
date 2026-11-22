import zoneinfo
from inspect import iscoroutinefunction

from django.utils import timezone
from django.utils.decorators import sync_and_async_middleware

# Set by theme/static/js/tether.js from the browser's Intl timezone.
TIMEZONE_COOKIE = "tz"


def activate_timezone(request) -> None:
    name = request.COOKIES.get(TIMEZONE_COOKIE)
    try:
        timezone.activate(zoneinfo.ZoneInfo(name)) if name else timezone.deactivate()
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        timezone.deactivate()


@sync_and_async_middleware
def timezone_middleware(get_response):
    """Render times in the viewer's timezone instead of UTC."""
    if iscoroutinefunction(get_response):

        async def middleware(request):
            activate_timezone(request)
            return await get_response(request)

    else:

        def middleware(request):
            activate_timezone(request)
            return get_response(request)

    return middleware
