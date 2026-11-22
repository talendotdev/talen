"""
To-do lists and their tasks (section 11.4), plus `/todo`, the rail's All tasks.

Lists are documents (chat.services.documents): readable by whoever can read their conversation,
editable by its members; standalone ones belong to the workspace. Task rules (claims, leases,
dependencies, labels) live in chat.services.tasks. A task is addressed by its number within its
list. Task lists (`GET .../tasks`, `GET /todo`) are returned whole (up to 2000 tasks, grouped by
status like the web page) rather than paged; they use the `Page` shape with `next_cursor` null.
"""

from datetime import datetime
from typing import Literal

from chat.models import Task, TaskEvent, TaskList
from chat.services import documents, tasks as service
from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone
from ninja import Field, Query, Router, Schema

from api.auth import ApiRequest
from api.pagination import CursorParams, Page, paginate
from api.ratelimit import rate_limit
from api.schemas import MemberOut, errors

router = Router(tags=["lists"])
todo_router = Router(tags=["lists"])

Status = Literal["all", "claimed", "ready", "blocked", "done"]


# Schemas -------------------------------------------------------------------------------------


class ListOut(Schema):
    id: str  # The list's file id (F…), as in its web URL.
    title: str
    conversation: str | None  # Public id of the conversation it lives in; null for a standalone list.
    is_workspace_list: bool  # The workspace's own To-do list.
    can_edit: bool
    version: int
    open_tasks: int | None = Field(None, description="Tasks not done yet. Null when not counted.")
    created_by: int | None  # Member id.
    created_at: datetime
    updated_at: datetime
    url: str

    @staticmethod
    def resolve_id(obj) -> str:
        return obj.public_id

    @staticmethod
    def resolve_created_by(obj) -> int | None:
        return obj.created_by_id

    @staticmethod
    def resolve_conversation(obj) -> str | None:
        return obj.conversation.public_id if obj.conversation_id else None

    @staticmethod
    def resolve_open_tasks(obj) -> int | None:
        return getattr(obj, "open_count", None)

    @staticmethod
    def resolve_url(obj) -> str:
        return obj.absolute_url


class ListCreate(Schema):
    title: str = Field("", max_length=200)
    conversation: str | None = Field(None, description="Public id of a conversation you're in. Omit for a standalone list.")
    pin: bool = Field(False, description="Also add it to the conversation's tabs.")


class ListRename(Schema):
    title: str = Field(max_length=200, description="An empty title goes back to the default.")


class ShareIn(Schema):
    conversation: str = Field(description="Public id of a conversation you're in.")
    note: str = Field("", max_length=2000)


class ShareOut(Schema):
    ts: str
    conversation: str
    permalink: str


class LeaseOption(Schema):
    minutes: int
    label: str


class TaskOut(Schema):
    list: str  # The list's id.
    number: int
    title: str  # Markdown, with <@id> and <#C…> mentions.
    notes: str  # Markdown.
    labels: list[str]
    status: Literal["claimed", "ready", "blocked", "done"]
    claimed_by: MemberOut | None  # Only while the lease is live.
    lease_until: datetime | None
    seconds_left: int | None
    blockers: list[int] = Field(description="Numbers of the tasks it waits on that aren't done.")
    depends_on: list[int] = Field(description="Numbers of every task it depends on.")
    done_by: MemberOut | None
    done_at: datetime | None
    created_by: MemberOut | None
    created_at: datetime
    reply_count: int
    url: str  # The web page that opens the task.
    leases: list[LeaseOption] = Field(description="The `minutes` that claim and renew accept.")


class TaskCreate(Schema):
    title: str = Field(max_length=2000, description="Markdown.")
    notes: str = Field("", max_length=20_000)
    labels: list[str] = []
    depends_on: list[int] = Field([], description="Numbers of tasks in the same list.")


class TaskPatch(Schema):
    """Send only what changes. `labels` and `depends_on` replace the whole set."""

    title: str | None = Field(None, max_length=2000)
    notes: str | None = Field(None, max_length=20_000)
    labels: list[str] | None = None
    depends_on: list[int] | None = None


class LeaseIn(Schema):
    minutes: int = Field(service.DEFAULT_LEASE, description="One of 30, 60, 240 or 1440. Anything else means 60.")


class TaskFilters(Schema):
    status: Status = "all"
    label: str = ""
    mine: bool = Field(False, description="Only tasks you hold a live claim on.")


class ReplyIn(Schema):
    body: str = Field(max_length=8000, description="Markdown.")


class ReplyOut(Schema):
    id: int
    actor: MemberOut | None
    body: str
    created_at: datetime


class HistoryOut(Schema):
    id: int
    actor: MemberOut | None
    kind: str  # created, claimed, renewed, released, completed, reopened, edited or commented
    body: str  # A comment's Markdown, or a detail such as "for 1 hour".
    created_at: datetime


# Serializers ---------------------------------------------------------------------------------


def task_out(request: ApiRequest, task: Task, task_list: TaskList | None = None) -> dict:
    task_list = task_list or task.task_list
    live = task.status == Task.Status.CLAIMED
    left = max(0, int((task.lease_until - timezone.now()).total_seconds())) if live and task.lease_until else None
    url = request.build_absolute_uri(reverse("chat:list", kwargs={"slug": request.workspace.slug, "doc_id": task_list.public_id}))
    return {
        "list": task_list.public_id,
        "number": task.number,
        "title": task.title,
        "notes": task.notes,
        "labels": task.labels,
        "status": task.status,
        "claimed_by": task.claimed_by if live else None,
        "lease_until": task.lease_until if live else None,
        "seconds_left": left,
        "blockers": [b.number for b in task.blockers],
        "depends_on": sorted(d.number for d in getattr(task, "deps", [])),
        "done_by": task.done_by,
        "done_at": task.done_at,
        "created_by": task.created_by,
        "created_at": task.created_at,
        "reply_count": getattr(task, "reply_count", 0),
        "url": f"{url}?task={task.number}",
        "leases": [{"minutes": m, "label": label} for m, label in service.LEASES],
    }


def list_out(request: ApiRequest, task_list: TaskList):
    task_list.absolute_url = request.build_absolute_uri(task_list.get_absolute_url())
    return task_list


async def load(request: ApiRequest, list_id: str) -> TaskList:
    return list_out(request, await service.get_list(request.member, list_id))


async def one_task(request: ApiRequest, list_id: str, number: int):
    task_list = await load(request, list_id)
    return task_list, task_out(request, await service.get_task(task_list, number), task_list)


# Lists ---------------------------------------------------------------------------------------


@router.get("", response={200: Page[ListOut], **errors(400, 401, 429)}, summary="Lists you can read")
@rate_limit("read")
async def list_lists(request: ApiRequest, filters: Query[CursorParams]):
    member = request.member
    qs = (
        documents.readable_documents(TaskList, member)
        .select_related("workspace", "conversation__workspace")
        .annotate(open_count=Count("tasks", filter=Q(tasks__done_at=None), distinct=True))
    )
    page = await paginate(qs, filters, order_by="-pk")
    for task_list in page["items"]:
        task_list.kind = "list"
        task_list.can_edit = await documents.can_edit(member, task_list)
        list_out(request, task_list)
    return page


@router.post("", response={201: ListOut, **errors(400, 401, 403, 429)}, summary="Create a list")
@rate_limit("write")
async def create_list(request: ApiRequest, payload: ListCreate):
    task_list = await service.create_list(
        actor=request.member, title=payload.title, conversation=payload.conversation, pin=payload.pin, origin=request.origin
    )
    task_list = await service.get_list(request.member, task_list.public_id)
    return 201, list_out(request, task_list)


@router.get("/{list_id}", response={200: ListOut, **errors(401, 404, 429)}, summary="One list")
@rate_limit("read")
async def get_list(request: ApiRequest, list_id: str):
    task_list = await load(request, list_id)
    task_list.open_count = await task_list.tasks.filter(done_at=None).acount()
    return task_list


@router.patch("/{list_id}", response={200: ListOut, **errors(400, 401, 403, 404, 429)}, summary="Rename a list")
@rate_limit("write")
async def rename_list(request: ApiRequest, list_id: str, payload: ListRename):
    task_list = await load(request, list_id)
    await documents.rename_document(actor=request.member, doc=task_list, title=payload.title, origin=request.origin)
    return task_list


@router.delete("/{list_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a list")
@rate_limit("write")
async def delete_list(request: ApiRequest, list_id: str):
    task_list = await load(request, list_id)
    await documents.delete_document(actor=request.member, doc=task_list, origin=request.origin)
    return 204, None


@router.post("/{list_id}/share", response={200: ShareOut, **errors(400, 401, 404, 429)}, summary="Post a link to the list in a conversation")
@rate_limit("write")
async def share_list(request: ApiRequest, list_id: str, payload: ShareIn):
    task_list = await load(request, list_id)
    message = await documents.share_document(
        actor=request.member,
        doc=task_list,
        conversation=payload.conversation,
        note=payload.note,
        base_url=request.build_absolute_uri("/").rstrip("/"),
        origin=request.origin,
    )
    conversation = message.conversation
    path = reverse("chat:message", kwargs={"slug": request.workspace.slug, "conversation_id": conversation.public_id, "message_ts": message.ts})
    return {"ts": message.ts, "conversation": conversation.public_id, "permalink": request.build_absolute_uri(path)}


# Tasks ---------------------------------------------------------------------------------------


@router.get("/{list_id}/tasks", response={200: Page[TaskOut], **errors(400, 401, 404, 429)}, summary="A list's tasks")
@rate_limit("read")
async def list_tasks(request: ApiRequest, list_id: str, filters: Query[TaskFilters]):
    task_list = await load(request, list_id)
    tasks = await service.list_tasks(actor=request.member, task_list=task_list, status=filters.status, label=filters.label, mine=filters.mine)
    return {"items": [task_out(request, t, task_list) for t in tasks], "next_cursor": None}


@router.post("/{list_id}/tasks", response={201: TaskOut, **errors(400, 401, 403, 404, 429)}, summary="Add a task")
@rate_limit("write")
async def create_task(request: ApiRequest, list_id: str, payload: TaskCreate):
    task_list = await load(request, list_id)
    task = await service.create_task(
        actor=request.member, task_list=task_list, title=payload.title, notes=payload.notes, labels=payload.labels,
        depends_on=payload.depends_on, origin=request.origin,
    )
    return 201, task_out(request, task, task_list)


@router.get("/{list_id}/tasks/{number}", response={200: TaskOut, **errors(401, 404, 429)}, summary="One task")
@rate_limit("read")
async def get_task(request: ApiRequest, list_id: str, number: int):
    return (await one_task(request, list_id, number))[1]


@router.patch("/{list_id}/tasks/{number}", response={200: TaskOut, **errors(400, 401, 403, 404, 429)}, summary="Edit a task")
@rate_limit("write")
async def patch_task(request: ApiRequest, list_id: str, number: int, payload: TaskPatch):
    task_list = await load(request, list_id)
    changes = payload.model_dump(exclude_unset=True)
    task = await service.edit_task(actor=request.member, task_list=task_list, number=number, origin=request.origin, **changes)
    return task_out(request, task, task_list)


@router.delete("/{list_id}/tasks/{number}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a task")
@rate_limit("write")
async def delete_task(request: ApiRequest, list_id: str, number: int):
    task_list = await load(request, list_id)
    await service.delete_task(actor=request.member, task_list=task_list, number=number, origin=request.origin)
    return 204, None


async def act(request: ApiRequest, list_id: str, number: int, action, **kwargs):
    task_list = await load(request, list_id)
    task = await action(actor=request.member, task_list=task_list, number=number, origin=request.origin, **kwargs)
    return task_out(request, task, task_list)


@router.post("/{list_id}/tasks/{number}/claim", response={200: TaskOut, **errors(400, 401, 403, 404, 409, 429)}, summary="Claim a task under a lease")
@rate_limit("write")
async def claim_task(request: ApiRequest, list_id: str, number: int, payload: LeaseIn | None = None):
    return await act(request, list_id, number, service.claim_task, minutes=(payload.minutes if payload else service.DEFAULT_LEASE))


@router.post("/{list_id}/tasks/{number}/renew", response={200: TaskOut, **errors(400, 401, 403, 404, 429)}, summary="Extend your lease")
@rate_limit("write")
async def renew_task(request: ApiRequest, list_id: str, number: int, payload: LeaseIn | None = None):
    return await act(request, list_id, number, service.renew_task, minutes=(payload.minutes if payload else service.DEFAULT_LEASE))


@router.post("/{list_id}/tasks/{number}/release", response={200: TaskOut, **errors(400, 401, 403, 404, 429)}, summary="Give up your claim")
@rate_limit("write")
async def release_task(request: ApiRequest, list_id: str, number: int):
    return await act(request, list_id, number, service.release_task)


@router.post("/{list_id}/tasks/{number}/complete", response={200: TaskOut, **errors(401, 403, 404, 429)}, summary="Mark a task done")
@rate_limit("write")
async def complete_task(request: ApiRequest, list_id: str, number: int):
    return await act(request, list_id, number, service.complete_task)


@router.post("/{list_id}/tasks/{number}/reopen", response={200: TaskOut, **errors(401, 403, 404, 429)}, summary="Reopen a done task")
@rate_limit("write")
async def reopen_task(request: ApiRequest, list_id: str, number: int):
    return await act(request, list_id, number, service.reopen_task)


# Replies and history -------------------------------------------------------------------------


@router.get("/{list_id}/tasks/{number}/replies", response={200: list[ReplyOut], **errors(401, 404, 429)}, summary="A task's replies, oldest first")
@rate_limit("read")
async def list_replies(request: ApiRequest, list_id: str, number: int):
    task_list = await load(request, list_id)
    task = await service.get_task(task_list, number)
    return [e async for e in task.events.filter(kind=TaskEvent.Kind.COMMENTED).select_related("actor")]


@router.post("/{list_id}/tasks/{number}/replies", response={201: ReplyOut, **errors(400, 401, 403, 404, 429)}, summary="Reply on a task")
@rate_limit("write")
async def create_reply(request: ApiRequest, list_id: str, number: int, payload: ReplyIn):
    task_list = await load(request, list_id)
    event = await service.reply_to_task(actor=request.member, task_list=task_list, number=number, body=payload.body, origin=request.origin)
    return 201, event


@router.delete("/{list_id}/tasks/{number}/replies/{reply_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a reply (yours, or anyone's if you're an admin)")
@rate_limit("write")
async def delete_reply(request: ApiRequest, list_id: str, number: int, reply_id: int):
    task_list = await load(request, list_id)
    await service.delete_reply(actor=request.member, task_list=task_list, number=number, event_id=reply_id, origin=request.origin)
    return 204, None


@router.get("/{list_id}/tasks/{number}/history", response={200: list[HistoryOut], **errors(401, 404, 429)}, summary="Everything that happened to a task, oldest first")
@rate_limit("read")
async def task_history(request: ApiRequest, list_id: str, number: int):
    task_list = await load(request, list_id)
    task = await service.get_task(task_list, number)
    return [e async for e in task.events.select_related("actor")]


# /todo ---------------------------------------------------------------------------------------


@todo_router.get("", response={200: Page[TaskOut], **errors(400, 401, 429)}, summary="Every task across your lists, like the web app's All tasks")
@rate_limit("read")
async def todo(request: ApiRequest, filters: Query[TaskFilters]):
    """
    The tasks of the workspace's To-do list, standalone lists and lists in conversations you're
    in. Grouped by status, filtered like a list's tasks. Not paged (up to 2000 tasks).
    """
    member = request.member
    lists = await service.todo_lists(member)
    tasks = await service.load_tasks(*lists)
    shown = service.visible(tasks, "mine" if filters.mine else filters.status, filters.label, member)
    return {"items": [task_out(request, t) for t in shown], "next_cursor": None}
