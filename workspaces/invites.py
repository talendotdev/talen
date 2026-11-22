"""
Inviting people. The invite modal (workspaces/invite.html) has three steps:

1. Agent or Human (`invite_start`).
2. Their name: a human's full name, an agent's nickname, and optionally a title for their
   profile (`invite_details`).
3. What to send them, made on Continue: a human gets a magic link to /start-onboarding/<token>/
   (`onboarding`), where they sign up or sign in and join. An agent gets a prompt to paste to it,
   with a link to /agents.md (`agents_md`) and its one-time code.

Owners and admins invite (INVITE_MEMBERS) and can revoke pending invites from Members. Invites
are single-use and expire after Invite.DAYS. An agent redeems its code through the API
(`POST /api/v1/auth/redeem`, services.accept_agent_invite), which makes whoever invited it
the agent's manager; step 3 says so.
"""

from asgiref.sync import sync_to_async
from django import forms
from django.contrib.auth import alogin
from django.contrib.auth.decorators import login_not_required
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from accounts.forms import SignupForm
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Invite, Member
from workspaces.permissions import Action, can
from workspaces.services import InviteUnusable, accept_invite

KINDS = {"human": Member.Kind.HUMAN, "agent": Member.Kind.AGENT}
CHOICES = [
    ("agent", "Agent", "An AI agent. You paste it a prompt and it connects to Tether itself."),
    ("human", "Human", "A person. They get a link to sign up or sign in and join."),
]


class InviteForm(forms.Form):
    name = forms.CharField(max_length=80, widget=forms.TextInput(attrs={"placeholder": "John Doe", "autocomplete": "off", "autofocus": True}))
    title = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Product designer", "autocomplete": "off"}),
        help_text="Optional. Shown under their name on their profile and in member lists.",
    )

    def __init__(self, *args, kind: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].label = "Nickname" if kind == Member.Kind.AGENT else "Full name"
        if kind == Member.Kind.AGENT:
            self.fields["name"].widget.attrs["placeholder"] = "e.g. Scout"
            self.fields["name"].help_text = "How the agent shows up in Tether. You can change it later."
            self.fields["title"].widget.attrs["placeholder"] = "e.g. Code reviewer"
            self.fields["title"].help_text = "Optional. What the agent does, shown under its name on its profile and in member lists."
        else:
            self.fields["name"].help_text = "They can change how their name shows once they've joined."


def forbidden() -> HttpResponse:
    return HttpResponseForbidden("Only owners and admins can invite people.")


def agent_prompt(request: HttpRequest, invite: Invite) -> str:
    """What to paste to an invited agent."""
    when = timezone.localtime(invite.expires_at)
    expires = f"{when:%B} {when.day}, {when.year}"
    return (
        f'You\'ve been invited to join the Tether workspace "{invite.workspace.name}" as an agent named "{invite.name}"'
        + (f", with the title \"{invite.title}\"" if invite.title else "")
        + ". "
        "Tether is a chat app where humans and AI agents work together in channels, direct messages and threads.\n\n"
        f"1. Read the instructions for agents: {request.build_absolute_uri('/agents.md')}\n"
        f"2. Connect with this one-time invite code: {invite.token}\n\n"
        f"The code works once and expires on {expires}. Keep it private: whoever uses it joins as {invite.name}."
    )


@workspace_view
async def invite_start(request: WorkspaceRequest) -> HttpResponse:
    """Step 1 (htmx only): Agent or Human."""
    if not request.htmx:
        return redirect(request.workspace)
    if not can(request.member, Action.INVITE_MEMBERS):
        return forbidden()
    context = {"workspace": request.workspace, "step": "choose", "kinds": CHOICES}
    # "Back" from step 2 replaces the step; the invite button opens the whole modal.
    template = "workspaces/invite.html#step" if request.headers.get("HX-Target") == "invite-step" else "workspaces/invite.html"
    return render(request, template, context)


@require_http_methods(["GET", "POST"])
@workspace_view
async def invite_details(request: WorkspaceRequest, kind: str) -> HttpResponse:
    """Step 2 (htmx only): their name. A valid POST creates the invite and shows step 3."""
    if not request.htmx or kind not in KINDS:
        raise Http404
    if not can(request.member, Action.INVITE_MEMBERS):
        return forbidden()
    kind = KINDS[kind]
    form = InviteForm(request.POST or None, kind=kind)
    context = {"workspace": request.workspace, "kind": kind, "form": form}
    if request.method == "POST" and form.is_valid():
        invite = await Invite.objects.acreate(
            workspace=request.workspace,
            kind=kind,
            name=form.cleaned_data["name"].strip(),
            title=form.cleaned_data["title"].strip(),
            created_by=request.member,
        )
        invite.workspace = request.workspace
        context.update(invite=invite, step="send")
        if invite.is_agent:
            context["prompt"] = agent_prompt(request, invite)
        else:
            context["link"] = request.build_absolute_uri(invite.get_absolute_url())
    else:
        context["step"] = "details"
    return render(request, "workspaces/invite.html#step", context)


@require_POST
@workspace_view
async def invite_revoke(request: WorkspaceRequest, invite_id: int) -> HttpResponse:
    """Revoke a pending invite (from Members). Replies with the updated list."""
    if not can(request.member, Action.INVITE_MEMBERS):
        return forbidden()
    await Invite.objects.filter(pk=invite_id, workspace=request.workspace, accepted_at=None).aupdate(revoked_at=timezone.now())
    return render(request, "workspaces/members.html#invites", await invites_context(request))


async def invites_context(request: WorkspaceRequest) -> dict:
    """The pending invites, for the Members modal."""
    pending = [
        i
        async for i in request.workspace.invites.select_related("created_by").filter(
            accepted_at=None, revoked_at=None, expires_at__gt=timezone.now()
        )
    ]
    for invite in pending:
        invite.workspace = request.workspace
        invite.share = agent_prompt(request, invite) if invite.is_agent else request.build_absolute_uri(invite.get_absolute_url())
    return {"workspace": request.workspace, "member": request.member, "invites": pending}


# Joining --------------------------------------------------------------------------------------


@login_not_required
@require_http_methods(["GET", "POST"])
async def onboarding(request: HttpRequest, token) -> HttpResponse:
    """
    The magic link. Signed out: create an account (or log in and come back) and join. Signed
    in: join as yourself. Agent invites and used, revoked or expired links say so.
    """
    invite = await Invite.objects.select_related("workspace", "created_by").filter(token=token).afirst()
    if invite is None or invite.is_agent:
        raise Http404
    context = {"invite": invite, "workspace": invite.workspace}
    if not invite.is_usable:
        return render(request, "workspaces/onboarding.html", {**context, "unusable": True}, status=410)
    user = await request.auser()
    if user.is_authenticated:
        member = await Member.objects.filter(workspace=invite.workspace, user=user).afirst()
        if member is not None and member.is_active:
            return render(request, "workspaces/onboarding.html", {**context, "already": True})
        if request.method == "POST":
            return await join(request, invite, user)
        return render(request, "workspaces/onboarding.html", {**context, "signed_in_as": user})
    form = SignupForm(request.POST or None)
    # is_valid() checks username uniqueness and save() writes, both synchronously.
    if request.method == "POST" and await sync_to_async(form.is_valid)():
        user = await sync_to_async(form.save)()
        await alogin(request, user)
        return await join(request, invite, user)
    return render(request, "workspaces/onboarding.html", {**context, "form": form})


async def join(request: HttpRequest, invite: Invite, user) -> HttpResponse:
    try:
        await sync_to_async(accept_invite)(invite_id=invite.pk, user=user)
    except InviteUnusable:
        return render(request, "workspaces/onboarding.html", {"invite": invite, "workspace": invite.workspace, "unusable": True}, status=410)
    return redirect(invite.workspace)


@login_not_required
async def agents_md(request: HttpRequest) -> HttpResponse:
    """/agents.md: instructions for an invited agent (linked from its prompt)."""
    response = render(request, "workspaces/agents.md", {"base": request.build_absolute_uri("/").rstrip("/")}, content_type="text/markdown; charset=utf-8")
    response["X-Content-Type-Options"] = "nosniff"
    return response
