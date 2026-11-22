"""
To-do lists: tasks, claims, dependencies, labels and replies. See chat.tasks for the rules.

Access follows the list (chat.services.documents): whoever can edit it changes tasks; readers
see them. Every change logs a TaskEvent, bumps the list's version and announces `doc.updated`
(`touch`), which is what open pages and agents watch.

Functions take the list (as `get_list` loaded it, with `can_edit`) or its public id.
Dependencies and `claim` etc. refer to tasks by their number within the list.
"""

import re
from datetime import timedelta

from django.db import IntegrityError
from django.db.models import Count, Max, Prefetch, Q
from django.utils import timezone

from chat.events import emit
from chat.models import Task, TaskEvent, TaskList
from chat.services import documents
from chat.services.errors import Conflict, Forbidden, Invalid, NotFound
from workspaces.models import Member

LEASES = [(30, "30 minutes"), (60, "1 hour"), (240, "4 hours"), (1440, "1 day")]
DEFAULT_LEASE = 60
MAX_LABELS = 12
MAX_TASKS = 1000
MAX_TITLE = 2000
MAX_NOTES = 20_000
MAX_REPLY = 8000
MAX_SHOWN = 2000  # Tasks one page loads (All tasks gathers several lists).
# How the list groups tasks, top to bottom.
ORDER = [Task.Status.CLAIMED, Task.Status.READY, Task.Status.BLOCKED, Task.Status.DONE]


def lease_label(minutes: int) -> str:
    return dict(LEASES).get(minutes, f"{minutes} minutes")


def clean_title(text: str) -> str:
    """A title as typed: Markdown, lines kept, trailing spaces and runs of blank lines trimmed."""
    text = re.sub(r"[ \t]+$", "", text.replace("\r\n", "\n"), flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_TITLE]


def clean_label(text: str) -> str:
    return " ".join(text.split())[:40].strip(" ,")


def clean_lease(minutes) -> int:
    """One of LEASES; anything else is the default, as the HTML form always did."""
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return DEFAULT_LEASE
    return value if value in dict(LEASES) else DEFAULT_LEASE


# Loading -------------------------------------------------------------------------------------


def with_people(qs):
    return qs.select_related("claimed_by", "done_by", "created_by")


def with_replies(qs):
    """With `reply_count`: the comments in each task's thread."""
    return qs.annotate(reply_count=Count("events", filter=Q(events__kind=TaskEvent.Kind.COMMENTED)))


def decorate(task: Task) -> Task:
    """Set `status` (done, claimed, blocked or ready), `status_label` and `blockers` (needs `deps` loaded)."""
    task.blockers = [d for d in getattr(task, "deps", []) if d.done_at is None]
    if task.done_at:
        task.status = Task.Status.DONE
    elif task.is_claimed:
        task.status = Task.Status.CLAIMED
    elif task.blockers:
        task.status = Task.Status.BLOCKED
    else:
        task.status = Task.Status.READY
    task.status_label = Task.Status(task.status).label
    return task


async def get_list(actor: Member, doc_id: str) -> TaskList:
    """The list with `can_edit` set, or NotFound if the actor can't read it."""
    return await documents.get_document(actor, "list", doc_id)


async def _list(actor: Member, task_list: TaskList | str, *, edit: bool = True) -> TaskList:
    if isinstance(task_list, str):
        task_list = await get_list(actor, task_list)
    elif not hasattr(task_list, "can_edit"):
        task_list.can_edit = await documents.can_edit(actor, task_list)
    if edit and not task_list.can_edit:
        raise Forbidden("You can't change this list.", code="read_only")
    return task_list


async def load_tasks(*task_lists: TaskList) -> list[Task]:
    """
    The lists' tasks with their dependencies, each with `status` and `blockers` set, and
    `task_list` (one of those given, so its `can_edit` comes along: rows use it).
    """
    by_id = {tl.pk: tl for tl in task_lists}
    deps = Prefetch("depends_on", queryset=Task.objects.only("id", "number", "title", "done_at"), to_attr="deps")
    tasks = [t async for t in with_replies(with_people(Task.objects.filter(task_list_id__in=by_id))).prefetch_related(deps)[:MAX_SHOWN]]
    for t in tasks:
        t.task_list = by_id[t.task_list_id]
        decorate(t)
    return tasks


async def get_task(task_list: TaskList, number: int) -> Task:
    deps = Prefetch("depends_on", queryset=with_people(Task.objects.all()), to_attr="deps")
    task = await with_replies(with_people(task_list.tasks.filter(number=number))).prefetch_related(deps).afirst()
    if task is None:
        raise NotFound("No such task.")
    for d in task.deps:
        decorate(d)
    return decorate(task)


def visible(tasks: list[Task], show: str, label: str, member: Member) -> list[Task]:
    """Filtered by `show` (a status, "all", or "mine": claimed by `member`) and `label`, grouped by status."""

    def shown(t: Task) -> bool:
        if show == "mine":
            return t.status == Task.Status.CLAIMED and t.claimed_by_id == member.pk
        return show == "all" or t.status == show

    order = {}  # Lists in the order given (the workspace's first, on All tasks).
    for t in tasks:
        order.setdefault(t.task_list_id, len(order))
    picked = [t for t in tasks if shown(t) and (not label or label in t.labels)]
    return sorted(
        picked,
        key=lambda t: (ORDER.index(t.status), -t.done_at.timestamp() if t.done_at else 0, order[t.task_list_id], t.number),
    )


async def list_tasks(*, actor: Member, task_list: TaskList | str, status: str = "all", label: str = "", mine: bool = False) -> list[Task]:
    """The list's tasks the actor can read, by `status` (or "all") and `label`; `mine` is those they've claimed."""
    task_list = await _list(actor, task_list, edit=False)
    if status != "all" and status not in Task.Status.values:
        raise Invalid(f"Status is one of: all, {', '.join(Task.Status.values)}.", code="invalid_status")
    return visible(await load_tasks(task_list), "mine" if mine else status, label, actor)


async def waiting_on(task: Task) -> set[int]:
    """Ids of the tasks that depend on `task`, directly or through others."""
    found: set[int] = set()
    frontier = {task.pk}
    while frontier:
        nxt = {pk async for pk in Task.depends_on.through.objects.filter(to_task_id__in=frontier).values_list("from_task_id", flat=True)}
        frontier = nxt - found
        found |= nxt
    return found


TODO_LISTS = 50  # Lists To-do gathers, most recently changed first.


async def workspace_list(workspace, member: Member) -> TaskList:
    """The workspace's own list (made the first time anyone opens To-do)."""
    task_list = await TaskList.objects.select_related("workspace").filter(workspace=workspace, is_workspace_list=True).afirst()
    if task_list is None:
        try:
            task_list = await TaskList.objects.acreate(workspace=workspace, is_workspace_list=True, title="To-do", created_by=member, updated_by=member)
        except IntegrityError:  # Someone else opened To-do at the same moment.
            task_list = await TaskList.objects.aget(workspace=workspace, is_workspace_list=True)
    task_list.workspace = workspace
    return task_list


async def todo_lists(actor: Member) -> list[TaskList]:
    """
    The lists that concern the actor (the rail's To-do): the workspace's own first, then
    standalone lists and lists in conversations they're in, most recently changed first, each
    with `open_count` and `can_edit`. Lists in public channels they haven't joined stay out.
    """
    own = await workspace_list(actor.workspace, actor)
    open_tasks = Count("tasks", filter=Q(tasks__done_at=None), distinct=True)
    lists = [
        tl
        async for tl in TaskList.objects.select_related("workspace", "conversation__workspace")
        .filter(workspace_id=actor.workspace_id)
        .filter(Q(pk=own.pk) | Q(conversation=None) | Q(conversation__memberships__member=actor, conversation__archived_at=None))
        .annotate(open_count=open_tasks)
        .distinct()
        .order_by("-is_workspace_list", "-updated_at")[:TODO_LISTS]
    ]
    for tl in lists:
        tl.kind = "list"
        tl.can_edit = await documents.can_edit(actor, tl)
    return lists


# Changes -------------------------------------------------------------------------------------


async def touch(actor: Member, task_list: TaskList, origin: str | None, task: Task | None = None, kind: str = "updated") -> None:
    """
    Bump the list's version, so open pages know to re-fetch, and tell them (`doc.updated`).
    With `task` (as it was before the change), also announce `task.<kind>` for agents:
    `payload` is `{"list", "number", "concerned"}`, where `concerned` are the members the task
    is "theirs" to (its creator and whoever held it, plus whoever just claimed or made it),
    which the default subscription follows (api.subscriptions). A deleted task has nothing
    left to render, so that's all its event keeps.
    """
    task_list.version += 1
    await TaskList.objects.filter(pk=task_list.pk).aupdate(version=task_list.version, updated_by=actor, updated_at=timezone.now())
    await documents.announce(task_list, actor, origin)
    if task is not None:
        concerned = {actor.pk} if kind in ("claimed", "created") else set()
        concerned |= {pk for pk in (task.created_by_id, task.claimed_by_id) if pk}
        await emit(
            task_list.workspace_id,
            f"task.{kind}",
            conversation_id=task_list.conversation_id or 0,
            origin=origin,
            payload={"list": task_list.public_id, "number": task.number, "concerned": sorted(concerned)},
            actor_id=actor.pk,
        )


async def log(task: Task, actor: Member, kind: str, body: str = "") -> None:
    await TaskEvent.objects.acreate(task=task, actor=actor, kind=kind, body=body)


async def create_list(*, actor: Member, title: str = "", conversation=None, pin: bool = False, folder_id=None, origin: str | None = None) -> TaskList:
    """A new list, standalone or in a conversation the actor is in (see documents.create_document)."""
    return await documents.create_document(actor=actor, kind="list", title=title, conversation=conversation, pin=pin, folder_id=folder_id, origin=origin)


async def _dependencies(task_list: TaskList, numbers) -> list[Task]:
    found = {t.number: t async for t in task_list.tasks.filter(number__in=list(numbers))}
    missing = [n for n in numbers if n not in found]
    if missing:
        raise Invalid(f"No such task in this list: #{missing[0]}.", code="unknown_dependency")
    return [found[n] for n in numbers]


async def create_task(
    *, actor: Member, task_list: TaskList | str, title: str, notes: str = "", labels=(), depends_on=(), origin: str | None = None
) -> Task:
    """Add a task to the end of the list. `depends_on` are numbers of tasks in the list."""
    task_list = await _list(actor, task_list)
    title = clean_title(title)
    if not title:
        raise Invalid("Give the task a title.", code="title_required")
    if await task_list.tasks.acount() >= MAX_TASKS:
        raise Invalid(f"A list can have up to {MAX_TASKS} tasks.", code="too_many_tasks")
    clean_labels = []
    for label in map(clean_label, labels):
        if label and label not in clean_labels:
            clean_labels.append(label)
    if len(clean_labels) > MAX_LABELS:
        raise Invalid(f"A task can have up to {MAX_LABELS} labels.", code="too_many_labels")
    dependencies = await _dependencies(task_list, list(depends_on))
    for _attempt in range(3):
        top = (await task_list.tasks.aaggregate(top=Max("number")))["top"] or 0
        try:
            task = await Task.objects.acreate(
                task_list=task_list, number=top + 1, title=title, notes=notes.strip()[:MAX_NOTES], labels=clean_labels, created_by=actor
            )
            break
        except IntegrityError:  # Someone else took that number in the meantime.
            continue
    else:
        raise Conflict("Too many tasks added at once; try again.", code="number_taken")
    if dependencies:
        await task.depends_on.aadd(*dependencies)
    await log(task, actor, TaskEvent.Kind.CREATED)
    await touch(actor, task_list, origin, task, "created")
    return await get_task(task_list, task.number)


async def edit_task(
    *,
    actor: Member,
    task_list: TaskList | str,
    number: int,
    title: str | None = None,
    notes: str | None = None,
    labels=None,
    depends_on=None,
    origin: str | None = None,
) -> Task:
    """
    Change a task. None leaves a field alone; `labels` and `depends_on` (numbers) replace the
    whole set. Dependencies must be in the list and can't form a cycle.
    """
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    updates = {}
    if title is not None:
        title = clean_title(title)
        if not title:
            raise Invalid("Give the task a title.", code="title_required")
        if title != task.title:
            updates["title"] = title
    if notes is not None and notes.strip()[:MAX_NOTES] != task.notes:
        updates["notes"] = notes.strip()[:MAX_NOTES]
    if updates:
        await Task.objects.filter(pk=task.pk).aupdate(**updates)
        await log(task, actor, TaskEvent.Kind.EDITED, "edited " + " and ".join({"title": "the title", "notes": "the notes"}[f] for f in updates))
    if labels is not None:
        wanted = list(dict.fromkeys(filter(None, map(clean_label, labels))))
        if len(wanted) > MAX_LABELS:
            raise Invalid(f"A task can have up to {MAX_LABELS} labels.", code="too_many_labels")
        for label in [x for x in task.labels if x not in wanted]:
            await remove_label(actor=actor, task_list=task_list, number=number, label=label, origin=origin, touch_list=False)
        for label in [x for x in wanted if x not in task.labels]:
            await add_label(actor=actor, task_list=task_list, number=number, label=label, origin=origin, touch_list=False)
    if depends_on is not None:
        wanted = {t.number: t for t in await _dependencies(task_list, list(depends_on))}
        have = {d.number for d in task.deps}
        for n in have - wanted.keys():
            await remove_dependency(actor=actor, task_list=task_list, number=number, on=n, origin=origin, touch_list=False)
        for n in wanted.keys() - have:
            await add_dependency(actor=actor, task_list=task_list, number=number, on=n, origin=origin, touch_list=False)
    await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


async def add_label(*, actor: Member, task_list, number: int, label: str, origin: str | None = None, touch_list: bool = True) -> Task:
    """Add a label (nothing if it's there already, empty, or the task has the most)."""
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    label = clean_label(label)
    if label and label not in task.labels and len(task.labels) < MAX_LABELS:
        await Task.objects.filter(pk=task.pk).aupdate(labels=[*task.labels, label])
        await log(task, actor, TaskEvent.Kind.EDITED, f"added the label {label}")
    if touch_list:
        await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


async def remove_label(*, actor: Member, task_list, number: int, label: str, origin: str | None = None, touch_list: bool = True) -> Task:
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    label = clean_label(label)
    if label in task.labels:
        await Task.objects.filter(pk=task.pk).aupdate(labels=[x for x in task.labels if x != label])
        await log(task, actor, TaskEvent.Kind.EDITED, f"removed the label {label}")
    if touch_list:
        await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


async def _other(task_list: TaskList, on) -> Task:
    try:
        return await task_list.tasks.aget(number=int(on))
    except (ValueError, TypeError, Task.DoesNotExist):
        raise Invalid("Pick a task from this list.", code="unknown_dependency") from None


async def add_dependency(*, actor: Member, task_list, number: int, on, origin: str | None = None, touch_list: bool = True) -> Task:
    """Make the task wait on task #`on` of the same list. Invalid if that would make a cycle."""
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    other = await _other(task_list, on)
    if other.pk == task.pk or other.pk in await waiting_on(task):
        raise Invalid(f"#{other.number} already waits on this task.", code="dependency_cycle")
    await task.depends_on.aadd(other)
    await log(task, actor, TaskEvent.Kind.EDITED, f"made this wait on #{other.number}")
    if touch_list:
        await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


async def remove_dependency(*, actor: Member, task_list, number: int, on, origin: str | None = None, touch_list: bool = True) -> Task:
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    other = await _other(task_list, on)
    await task.depends_on.aremove(other)
    await log(task, actor, TaskEvent.Kind.EDITED, f"stopped this waiting on #{other.number}")
    if touch_list:
        await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


# Claims --------------------------------------------------------------------------------------


async def claim_task(*, actor: Member, task_list, number: int, minutes: int = DEFAULT_LEASE, origin: str | None = None) -> Task:
    """
    Claim the task under a lease of `minutes` (one of LEASES; anything else is the default).
    Invalid if it's done or blocked; Conflict `already_claimed` if someone else holds a live lease.
    Claiming your own task again just restarts the lease.
    """
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    now = timezone.now()
    if task.status == Task.Status.DONE:
        raise Invalid("It's done. Reopen it first.", code="done")
    if task.status == Task.Status.BLOCKED:
        raise Invalid("It's waiting on other tasks.", code="blocked")
    if task.is_claimed and task.claimed_by_id != actor.pk:
        raise Conflict(f"{task.claimed_by.display_name} has claimed it.", code="already_claimed")
    lease = clean_lease(minutes)
    until = now + timedelta(minutes=lease)
    # Only claim if nobody else holds a live lease, even if they claimed since we looked.
    # A new lease starts with no warning or expiry announced (the scheduler, chat.scheduler, sets them).
    fresh = {"lease_until": until, "lease_warned_at": None, "lease_expired_at": None}
    claimed = await Task.objects.filter(pk=task.pk, done_at=None).exclude(lease_until__gt=now, claimed_by__isnull=False).aupdate(
        claimed_by=actor, **fresh
    ) or await Task.objects.filter(pk=task.pk, claimed_by=actor).aupdate(**fresh)
    if not claimed:
        raise Conflict("Someone else claimed it first.", code="already_claimed")
    await log(task, actor, TaskEvent.Kind.CLAIMED, f"for {lease_label(lease)}")
    await touch(actor, task_list, origin, task, "claimed")
    return await get_task(task_list, number)


async def _own_claim(actor: Member, task_list, number: int):
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    if not (task.is_claimed and task.claimed_by_id == actor.pk):
        raise Invalid("Only whoever holds the claim can do that.", code="not_your_claim")
    return task_list, task


async def renew_task(*, actor: Member, task_list, number: int, minutes: int = DEFAULT_LEASE, origin: str | None = None) -> Task:
    """Extend your own live claim to `minutes` from now. Invalid `not_your_claim` otherwise."""
    task_list, task = await _own_claim(actor, task_list, number)
    lease = clean_lease(minutes)
    await Task.objects.filter(pk=task.pk).aupdate(
        lease_until=timezone.now() + timedelta(minutes=lease), lease_warned_at=None, lease_expired_at=None
    )
    await log(task, actor, TaskEvent.Kind.RENEWED, f"for {lease_label(lease)}")
    await touch(actor, task_list, origin, task, "updated")
    return await get_task(task_list, number)


async def release_task(*, actor: Member, task_list, number: int, origin: str | None = None) -> Task:
    """Give up your own live claim. Invalid `not_your_claim` otherwise (an expired lease has lapsed already)."""
    task_list, task = await _own_claim(actor, task_list, number)
    await Task.objects.filter(pk=task.pk).aupdate(claimed_by=None, lease_until=None, lease_warned_at=None, lease_expired_at=None)
    await log(task, actor, TaskEvent.Kind.RELEASED)
    await touch(actor, task_list, origin, task, "released")
    return await get_task(task_list, number)


async def complete_task(*, actor: Member, task_list, number: int, origin: str | None = None) -> Task:
    """Mark it done, ending any claim. Does nothing (but still announces) if it already is."""
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    if task.done_at is None:
        await Task.objects.filter(pk=task.pk).aupdate(
            done_at=timezone.now(), done_by=actor, claimed_by=None, lease_until=None, lease_warned_at=None, lease_expired_at=None
        )
        await log(task, actor, TaskEvent.Kind.COMPLETED)
        await touch(actor, task_list, origin, task, "completed")
    else:
        await touch(actor, task_list, origin)
    return await get_task(task_list, number)


async def reopen_task(*, actor: Member, task_list, number: int, origin: str | None = None) -> Task:
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    if task.done_at is not None:
        await Task.objects.filter(pk=task.pk).aupdate(done_at=None, done_by=None)
        await log(task, actor, TaskEvent.Kind.REOPENED)
        await touch(actor, task_list, origin, task, "reopened")
    else:
        await touch(actor, task_list, origin)
    return await get_task(task_list, number)


async def delete_task(*, actor: Member, task_list, number: int, origin: str | None = None) -> None:
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    await task.adelete()
    await touch(actor, task_list, origin, task, "deleted")


# Replies -------------------------------------------------------------------------------------


async def reply_to_task(*, actor: Member, task_list, number: int, body: str, origin: str | None = None) -> TaskEvent:
    """Reply in the task's thread. Replies are TaskEvents of kind `commented`, stored with the task's log."""
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    body = body.strip()[:MAX_REPLY]
    if not body:
        raise Invalid("Write something.", code="body_required")
    event = await TaskEvent.objects.acreate(task=task, actor=actor, kind=TaskEvent.Kind.COMMENTED, body=body)
    event.actor = actor
    await touch(actor, task_list, origin, task, "replied")
    return event


async def delete_reply(*, actor: Member, task_list, number: int, event_id, origin: str | None = None) -> None:
    """Delete a reply: your own, or anyone's if you're an admin."""
    task_list = await _list(actor, task_list)
    task = await get_task(task_list, number)
    try:
        pk = int(event_id)
    except (TypeError, ValueError):
        pk = 0
    event = await task.events.filter(pk=pk, kind=TaskEvent.Kind.COMMENTED).afirst()
    if event is None:
        raise NotFound("No such reply.")
    if event.actor_id != actor.pk and not actor.is_admin:
        raise Forbidden("You can only delete your own replies.", code="not_your_reply")
    await event.adelete()
    await touch(actor, task_list, origin, task, "updated")
