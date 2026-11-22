from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import alogin, alogout
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import AuthenticationForm
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.forms import SignupForm


def safe_next_url(request: HttpRequest) -> str:
    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return next_url
    return settings.LOGIN_REDIRECT_URL


@login_not_required
async def login(request: HttpRequest) -> HttpResponse:
    if (await request.auser()).is_authenticated:
        return redirect(safe_next_url(request))
    form = AuthenticationForm(request, data=request.POST or None)
    # is_valid() runs authenticate(), which queries the database synchronously.
    if request.method == "POST" and await sync_to_async(form.is_valid)():
        await alogin(request, form.get_user())
        return redirect(safe_next_url(request))
    return render(request, "accounts/login.html", {"form": form, "next": safe_next_url(request)})


@login_not_required
async def signup(request: HttpRequest) -> HttpResponse:
    if (await request.auser()).is_authenticated:
        return redirect(safe_next_url(request))
    form = SignupForm(request.POST or None)
    # is_valid() checks username uniqueness and save() writes, both synchronously.
    if request.method == "POST" and await sync_to_async(form.is_valid)():
        user = await sync_to_async(form.save)()
        await alogin(request, user)
        return redirect(safe_next_url(request))
    return render(request, "accounts/signup.html", {"form": form, "next": safe_next_url(request)})


@require_POST
async def logout(request: HttpRequest) -> HttpResponse:
    await alogout(request)
    return redirect("accounts:login")


async def preferences(request: HttpRequest) -> HttpResponse:
    """
    The Preferences modal (htmx only): pick a theme. Picking one sets the `theme` cookie and
    applies it in place (theme/static/js/tether.js), so there's nothing to submit.
    """
    if not request.htmx:
        return redirect(settings.LOGIN_REDIRECT_URL)
    return render(request, "accounts/preferences.html")
