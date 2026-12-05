"""
Moving between pages of a workspace without reloading the page (docs/frontend.md, Navigation).

Links in the workspace shell are boosted (tether.js): htmx fetches the page with `HX-Boosted`
and swaps it into `#workspace-view` (the rail, sidebar, main pane and thread pane), so the top
bar, the popovers and the live connection stay. Back and forward re-fetch the page the same way,
with `HX-History-Restore-Request`, since htmx's history cache is off. Both are *navigation
requests*, and this middleware:

- Hides them from views: `request.htmx` is falsy, so a view that answers htmx requests with a
  fragment (a thread pane, a task pane, the list's `#tasks`) renders its whole page instead.
  `request.navigation` says it's one.
- Has the shell render only `#workspace-view`'s contents (`layout`, called by
  `chat.views.shell_context`), and tells htmx where they go (`HX-Retarget`, `HX-Reswap`) and which
  URL to push (`HX-Push-Url`: the one finally served, after redirects).
- Turns any other answer (a file, a page outside the shell, an error, the login page after the
  session expired) into a full page load, so it's never swapped into the shell.
"""

from asgiref.sync import iscoroutinefunction, markcoroutinefunction
from django.utils.cache import patch_vary_headers
from django_htmx.http import HttpResponseClientRedirect, HttpResponseClientRefresh
from django_htmx.middleware import HtmxDetails

# Where navigations swap (chat/shell.html). tether.js uses the same selector.
TARGET = "#workspace-view"
LAYOUT = "chat/shell_view.html"
FULL_LAYOUT = "base.html"


class NavigationDetails(HtmxDetails):
    """`request.htmx` during a navigation: the headers are all there, but it's falsy."""

    def __bool__(self) -> bool:
        return False


def is_navigation(request) -> bool:
    htmx = getattr(request, "htmx", None)
    return bool(htmx) and (htmx.boosted or htmx.history_restore_request)


def show_toolbar(request) -> bool:
    """The debug toolbar's SHOW_TOOLBAR_CALLBACK. It runs before HtmxMiddleware, so it reads the headers."""
    from debug_toolbar.middleware import show_toolbar as default

    headers = request.headers
    navigating = headers.get("HX-Boosted") == "true" or headers.get("HX-History-Restore-Request") == "true"
    return not navigating and default(request)


def layout(request) -> str:
    """The template chat/shell.html extends: the whole page, or only #workspace-view's contents."""
    if getattr(request, "navigation", False):
        request.renders_view = True
        return LAYOUT
    return FULL_LAYOUT


def finish(request, response):
    patch_vary_headers(response, ("HX-Request", "HX-Boosted", "HX-History-Restore-Request"))
    if 300 <= response.status_code < 400:
        return response  # The browser follows it, with the same headers.
    if response.status_code == 200 and getattr(request, "renders_view", False):
        response["HX-Retarget"] = TARGET
        response["HX-Reswap"] = "innerHTML"
        if request.htmx.boosted:
            response["HX-Push-Url"] = request.get_full_path()
        return response
    if request.method == "GET":
        return HttpResponseClientRedirect(request.get_full_path())
    return HttpResponseClientRefresh()  # A boosted form whose answer isn't a page: start over.


class NavigationMiddleware:
    """After django_htmx's HtmxMiddleware."""

    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        self.async_mode = iscoroutinefunction(get_response)
        if self.async_mode:
            markcoroutinefunction(self)

    def __call__(self, request):
        if self.async_mode:
            return self.__acall__(request)
        if not self.start(request):
            return self.get_response(request)
        return finish(request, self.get_response(request))

    async def __acall__(self, request):
        if not self.start(request):
            return await self.get_response(request)
        return finish(request, await self.get_response(request))

    @staticmethod
    def start(request) -> bool:
        request.navigation = is_navigation(request)
        if request.navigation:
            request.htmx = NavigationDetails(request)
        return request.navigation
