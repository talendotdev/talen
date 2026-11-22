from asgiref.sync import sync_to_async
from django.db import IntegrityError
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django_htmx.http import HttpResponseClientRedirect

from chat.display import decorate
from chat.forms import ChannelForm, MessageForm
from chat.models import GENERAL_CHANNEL, Conversation, ConversationMember, Message
from chat.services import create_channel, ensure_general
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.views import user_workspaces

PAGE_SIZE = 50


def last_conversation_key(workspace_id: int) -> str:
    return f"last_conversation:{workspace_id}"


async def get_conversation(request: WorkspaceRequest, conversation_id: str) -> Conversation:
    """A conversation in the current workspace that the member may read, or 404."""
    conversation = (
        await Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, public_id=conversation_id)
        .afirst()
    )
    if conversation is None:
        raise Http404
    conversation.is_member = await ConversationMember.objects.filter(
        conversation=conversation, member=request.member
    ).aexists()
    # Any workspace member can read a channel. DMs are visible only to their participants.
    if not conversation.is_channel and not conversation.is_member:
        raise Http404
    return conversation


async def load_page(conversation: Conversation, before_id: int | None = None) -> tuple[list[Message], bool]:
    """
    The newest PAGE_SIZE top-level messages (older than `before_id`, if given), oldest first,
    and whether there are older ones. Fetches one extra message so the first message on the
    page is decorated relative to the one before it.
    """
    qs = conversation.messages.filter(parent=None).select_related("author").order_by("-id")
    if before_id is not None:
        qs = qs.filter(id__lt=before_id)
    rows = [m async for m in qs[: PAGE_SIZE + 1]]
    has_more = len(rows) > PAGE_SIZE
    page = rows[:PAGE_SIZE][::-1]
    return list(decorate(page, previous=rows[PAGE_SIZE] if has_more else None)), has_more


async def shell_context(request: WorkspaceRequest, current: Conversation | None = None) -> dict:
    """Context for chat/shell.html: the sidebar and workspace switcher."""
    channels = [
        c
        async for c in Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, memberships__member=request.member)
        .order_by("name")
    ]
    return {
        "workspace": request.workspace,
        "member": request.member,
        "workspaces": await user_workspaces(await request.auser()),
        "channels": channels,
        "dms": [],
        "current": current,
    }


@workspace_view
async def workspace_home(request: WorkspaceRequest) -> HttpResponse:
    """Open the conversation the member had open last, falling back to #general."""
    conversations = Conversation.objects.select_related("workspace").filter(workspace=request.workspace)
    last_pk = await request.session.aget(last_conversation_key(request.workspace.pk))
    if last_pk and (conversation := await conversations.filter(pk=last_pk).afirst()):
        return redirect(conversation)
    general = await conversations.filter(kind=Conversation.Kind.CHANNEL, name=GENERAL_CHANNEL).afirst()
    if general is None:
        # Workspaces made outside workspaces.services.create_workspace (admin, shell) lack it.
        general = await sync_to_async(ensure_general)(request.workspace)
        general.workspace = request.workspace
    return redirect(general)


@workspace_view
async def conversation_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    conversation = await get_conversation(request, conversation_id)
    await request.session.aset(last_conversation_key(request.workspace.pk), conversation.pk)
    messages, has_more = await load_page(conversation)
    context = await shell_context(request, current=conversation)
    context.update(conversation=conversation, messages=messages, has_more=has_more)
    return render(request, "chat/conversation.html", context)


@workspace_view
async def messages_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """GET ?before=<id>: an older page of history. POST: send a message."""
    conversation = await get_conversation(request, conversation_id)

    if request.method == "GET":
        try:
            before_id = int(request.GET["before"])
        except (KeyError, ValueError):
            return HttpResponseBadRequest("`before` must be a message id.")
        messages, has_more = await load_page(conversation, before_id=before_id)
        return render(
            request,
            "chat/conversation.html#history",
            {"workspace": request.workspace, "conversation": conversation, "messages": messages, "has_more": has_more},
        )

    if request.method != "POST":
        return HttpResponse(status=405)
    if not conversation.is_member:
        return HttpResponse("Join the channel to post.", status=403)
    form = MessageForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest()
    message = await Message.objects.acreate(
        conversation=conversation, author=request.member, body=form.cleaned_data["body"]
    )
    previous = (
        await conversation.messages.filter(parent=None, id__lt=message.id).order_by("-id").afirst()
    )
    return render(
        request,
        "chat/conversation.html#message_list",
        {"messages": decorate([message], previous=previous)},
    )


@require_POST
@workspace_view
async def join_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    conversation = await get_conversation(request, conversation_id)
    if conversation.is_channel:
        await ConversationMember.objects.aget_or_create(conversation=conversation, member=request.member)
    return redirect(conversation)


@workspace_view
async def channel_new(request: WorkspaceRequest) -> HttpResponse:
    """A modal form (htmx only). On success the browser is redirected to the new channel."""
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    form = ChannelForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        name = form.cleaned_data["name"]
        taken = Conversation.objects.filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, name=name)
        if not await taken.aexists():
            try:
                channel = await sync_to_async(create_channel)(
                    workspace=request.workspace, creator=request.member, name=name, topic=form.cleaned_data["topic"]
                )
            except IntegrityError:
                pass  # Created by someone else in the meantime.
            else:
                channel.workspace = request.workspace
                return HttpResponseClientRedirect(channel.get_absolute_url())
        form.add_error("name", f"#{name} already exists.")
    # The whole dialog on GET; only the form when re-rendering errors into the open dialog.
    template = "chat/channel_new.html#form" if request.method == "POST" else "chat/channel_new.html"
    return render(request, template, {"form": form, "workspace": request.workspace})
