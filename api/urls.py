"""
Mounted at /api/v1/ by tether/urls.py, as the "api" namespace.

LoginRequiredMiddleware sends every view without `login_required = False` to the login page, and
ninja's generated views don't set it, so each gets the flag here (the API has its own auth: a
401 with JSON, not a redirect).
"""

from api.api import api

app_name = "api"

urlpatterns = list(api.urls[0])


def exempt_from_login(patterns) -> None:
    for pattern in patterns:
        if hasattr(pattern, "url_patterns"):
            exempt_from_login(pattern.url_patterns)
        else:
            pattern.callback.login_required = False


exempt_from_login(urlpatterns)
