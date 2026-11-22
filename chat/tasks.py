"""
To-do lists (TaskList, Task, TaskEvent), after Vercel Board's tasks.

- A task is ready until someone claims it. A claim is a lease (LEASES): the task is theirs, "in
  progress", until the lease runs out, unless they renew it or release it first. An expired
  lease just lapses; the task is ready again for anyone.
- A task can depend on others in its list. While any of those isn't done, it's blocked and can't
  be claimed. Dependencies can't form a cycle.
- Labels are free-form strings, like "urgent" or "kind=bug". Clicking one filters the list.
- Every change is a TaskEvent (who did what), shown with the comments in the task's pane.

Access follows the list (chat.documents): whoever can edit it can do all of the above; readers
see it. Each change publishes the list's `doc.updated`, and open pages re-fetch it (tasks.js).
"""

from datetime import timedelta

from django.db import IntegrityError
from django.db.models import Max, Prefetch
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from chat.documents import load_document, page_context, publish
from chat.markdown import render as render_markdown
from chat.models import Task, TaskEvent
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view

LEASES = [(30, "30 minutes"), (60, "1 hour"), (240, "4 hours"), (1440, "1 day")]
DEFAULT_LEASE = 60
MAX_LABELS = 12
MAX_TASKS = 1000
MAX_TITLE = 2000
MAX_SHOWN = 2000  # Tasks one page loads (All tasks gathers several lists).
# Tells the page to re-fetch its tasks with its current filters (tasks.js), as a live update does.
TRIGGER = "tether:tasks-changed"
FILTERS = [("all", "All"), ("ready", "Ready"), ("claimed", "In progress"), ("blocked", "Blocked"), ("done", "Done")]
# How the list groups tasks, top to bottom.
ORDER = [Task.Status.CLAIMED, Task.Status.READY, Task.Status.BLOCKED, Task.Status.DONE]


def lease_label(minutes: int) -> str:
    return dict(LEASES).get(minutes, f"{minutes} minutes")


def clean_title(text: str) -> str:
    """A title as typed: Markdown, lines kept, trailing spaces and runs of blank lines trimmed."""
    import re

    text = re.sub(r"[ \t]+$", "", text.replace("\r\n", "\n"), flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_TITLE]


def clean_label(text: str) -> str:
    return " ".join(text.split())[:40].strip(" ,")


# Loading -------------------------------------------------------------------------------------


def with_people(qs):
    return qs.select_related("claimed_by", "done_by", "created_by")


async def load_tasks(*task_lists) -> list[Task]:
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


def with_replies(qs):
    """With `reply_count`: the comments in each task's thread."""
    from django.db.models import Count, Q

    return qs.annotate(reply_count=Count("events", filter=Q(events__kind=TaskEvent.Kind.COMMENTED)))


async def render_texts(viewer, tasks=(), events=()) -> None:
    """
    Render Markdown with its mentions resolved: each task's `title_html` (and `title_row`,
    without links, for a row that is a link itself, and `title_text`, plain), and each comment's
    `html`.
    """
    from chat.markdown import mentioned_ids, without_links
    from chat.markdown import preview as plain
    from workspaces.models import Member

    comments = [e for e in events if e.kind == TaskEvent.Kind.COMMENTED]
    ids = set().union(set(), *(mentioned_ids(t.title)[0] for t in tasks), *(mentioned_ids(e.body)[0] for e in comments))
    members = {m.pk: m async for m in Member.objects.filter(pk__in=ids, workspace_id=viewer.workspace_id)} if ids else {}
    card = reverse("workspaces:profile_card", kwargs={"slug": viewer.workspace.slug, "member_id": 0})
    from chat.links import load_channels

    channels = await load_channels([t.title for t in tasks] + [e.body for e in comments], viewer.workspace_id)

    def here(obj) -> int | None:
        """The conversation of the task's list, where its private channel may be named (if loaded)."""
        task = obj if isinstance(obj, Task) else obj._state.fields_cache.get("task")
        task_list = task._state.fields_cache.get("task_list") if task is not None else None
        return task_list.conversation_id if task_list is not None else None

    for t in tasks:
        t.title_html = render_markdown(t.title, members=members, viewer_id=viewer.pk, card_url=card, channels=channels, here=here(t))
        t.title_row = without_links(t.title_html)
        t.title_text = plain(t.title, members, channels, here(t))
    for e in comments:
        e.html = render_markdown(e.body, members=members, viewer_id=viewer.pk, card_url=card, channels=channels, here=here(e))


def decorate(task: Task) -> Task:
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


async def get_task(task_list, number: int) -> Task:
    deps = Prefetch("depends_on", queryset=with_people(Task.objects.all()), to_attr="deps")
    task = await with_people(task_list.tasks.filter(number=number)).prefetch_related(deps).afirst()
    if task is None:
        raise Http404
    for d in task.deps:
        decorate(d)
    return decorate(task)


def visible(tasks: list[Task], show: str, label: str, member) -> list[Task]:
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


def list_url(task_list) -> str:
    return task_list.get_absolute_url()


async def list_context(request: WorkspaceRequest, task_list) -> dict:
    """What one list's tasks (chat/list.html#tasks) need, with `?show=` and `?label=` applied."""
    tasks = await load_tasks(task_list)
    context = tasks_context(request, tasks, FILTERS)
    await render_texts(request.member, context["tasks"])
    return {"doc": task_list, **context}


def tasks_context(request: WorkspaceRequest, tasks: list[Task], filters) -> dict:
    show = request.GET.get("show", "all")
    show = show if show in dict(filters) else "all"
    label = request.GET.get("label", "")
    counts = {status: sum(t.status == status for t in tasks) for status in Task.Status.values}
    counts["mine"] = sum(t.status == Task.Status.CLAIMED and t.claimed_by_id == request.member.pk for t in tasks)
    return {
        "workspace": request.workspace,
        "member": request.member,
        "tasks": visible(tasks, show, label, request.member),
        "task_count": len(tasks),
        "counts": counts,
        "filters": filters,
        "show": show,
        "label": label,
        "leases": LEASES,
    }


async def pane_context(request: WorkspaceRequest, task_list, task: Task) -> dict:
    events = [e async for e in task.events.select_related("actor")]
    for e in events:
        e.can_delete = e.kind == TaskEvent.Kind.COMMENTED and task_list.can_edit and (e.actor_id == request.member.pk or request.member.is_admin)
    dependents = [decorate(t) async for t in with_people(task.dependents.all())]
    # Candidates for "blocked by": any other task that doesn't (even indirectly) wait on this one.
    waiting = await waiting_on(task)
    choices = [t async for t in task_list.tasks.exclude(pk__in=waiting | {task.pk}).exclude(pk__in=[d.pk for d in task.deps]).only("id", "number", "title")]
    await render_texts(request.member, [task, *task.deps, *dependents, *choices], events)
    return {
        "workspace": request.workspace,
        "member": request.member,
        "doc": task_list,
        "task": task,
        "events": events,
        "dependents": dependents,
        "dependency_choices": choices,
        "leases": LEASES,
        "is_mine": task.is_claimed and task.claimed_by_id == request.member.pk,
    }


async def waiting_on(task: Task) -> set[int]:
    """Ids of the tasks that depend on `task`, directly or through others."""
    found: set[int] = set()
    frontier = {task.pk}
    while frontier:
        nxt = {pk async for pk in Task.depends_on.through.objects.filter(to_task_id__in=frontier).values_list("from_task_id", flat=True)}
        frontier = nxt - found
        found |= nxt
    return found


# Pages ---------------------------------------------------------------------------------------


@workspace_view
async def list_view(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
    """The list's page. `?task=<number>` opens that task's pane. Over htmx, just the tasks (filters, live refreshes)."""
    task_list = await load_document(request, "list", doc_id)
    if request.htmx and request.headers.get("HX-Target") == "tasks":
        return render(request, "chat/list.html#tasks", await list_context(request, task_list))
    context = await page_context(request, task_list)
    context.update(await list_context(request, task_list))
    number = request.GET.get("task", "")
    if number.isdigit():
        context.update(await pane_context(request, task_list, await get_task(task_list, int(number))))
    return render(request, "chat/list.html", context)


@workspace_view
async def task_view(request: WorkspaceRequest, doc_id: str, number: int) -> HttpResponse:
    """A task's pane (htmx only, into #thread-pane). A direct visit opens the list with it."""
    task_list = await load_document(request, "list", doc_id)
    if not request.htmx:
        from django.shortcuts import redirect

        return redirect(f"{list_url(task_list)}?task={number}")
    task = await get_task(task_list, number)
    return render(request, "chat/list.html#pane", await pane_context(request, task_list, task))


# Changes -------------------------------------------------------------------------------------


def forbidden() -> HttpResponse:
    return HttpResponseForbidden("You can't change this list.")


async def changed(request: WorkspaceRequest, task_list) -> None:
    """Bump the list's version, so open pages know to re-fetch, and tell them."""
    from chat.models import TaskList

    task_list.version += 1
    await TaskList.objects.filter(pk=task_list.pk).aupdate(version=task_list.version, updated_by=request.member, updated_at=timezone.now())
    publish(request, task_list)


async def log(task: Task, request: WorkspaceRequest, kind: str, body: str = "") -> None:
    await TaskEvent.objects.acreate(task=task, actor=request.member, kind=kind, body=body)


@require_POST
@workspace_view
async def task_new(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
    """POST `body` (the composer's Markdown) or `title`: add a task to the end of the list."""
    task_list = await load_document(request, "list", doc_id)
    if not task_list.can_edit:
        return forbidden()
    title = clean_title(request.POST.get("body") or request.POST.get("title", ""))
    if not title:
        return HttpResponseBadRequest("Give the task a title.")
    if await task_list.tasks.acount() >= MAX_TASKS:
        return HttpResponseBadRequest(f"A list can have up to {MAX_TASKS} tasks.")
    for _attempt in range(3):
        top = (await task_list.tasks.aaggregate(top=Max("number")))["top"] or 0
        try:
            task = await Task.objects.acreate(task_list=task_list, number=top + 1, title=title, created_by=request.member)
            break
        except IntegrityError:  # Someone else took that number in the meantime.
            continue
    else:
        return HttpResponse("Too many tasks added at once; try again.", status=409)
    await log(task, request, TaskEvent.Kind.CREATED)
    await changed(request, task_list)
    return triggered(HttpResponse())


@require_POST
@workspace_view
async def task_action(request: WorkspaceRequest, doc_id: str, number: int) -> HttpResponse:
    """
    POST `action`:
    - claim (`minutes`, one of LEASES), renew (`minutes`), release, complete, reopen;
    - edit (`title`, `notes`), label (`label` to add), unlabel (`label`);
    - depend (`on`: a task number), undepend (`on`); uncomment (`event`: delete a reply); delete.
    Replies are posted to `task_comment`.
    Replies with the task's pane (`from=list`: nothing), and has the page re-fetch its tasks.
    """
    task_list = await load_document(request, "list", doc_id)
    if not task_list.can_edit:
        return forbidden()
    task = await get_task(task_list, number)
    action = request.POST.get("action")
    now = timezone.now()
    me = request.member

    def minutes() -> int:
        try:
            value = int(request.POST.get("minutes", DEFAULT_LEASE))
        except ValueError:
            value = DEFAULT_LEASE
        return value if value in dict(LEASES) else DEFAULT_LEASE

    if action == "claim":
        if task.status == Task.Status.DONE:
            return HttpResponseBadRequest("It's done. Reopen it first.")
        if task.status == Task.Status.BLOCKED:
            return HttpResponseBadRequest("It's waiting on other tasks.")
        if task.is_claimed and task.claimed_by_id != me.pk:
            return HttpResponse(f"{task.claimed_by.display_name} has claimed it.", status=409)
        lease = minutes()
        # Only claim if nobody else holds a live lease, even if they claimed since we looked.
        claimed = await Task.objects.filter(pk=task.pk, done_at=None).exclude(lease_until__gt=now, claimed_by__isnull=False).aupdate(
            claimed_by=me, lease_until=now + timedelta(minutes=lease)
        ) or await Task.objects.filter(pk=task.pk, claimed_by=me).aupdate(lease_until=now + timedelta(minutes=lease))
        if not claimed:
            return HttpResponse("Someone else claimed it first.", status=409)
        await log(task, request, TaskEvent.Kind.CLAIMED, f"for {lease_label(lease)}")
    elif action in ("renew", "release"):
        if not (task.is_claimed and task.claimed_by_id == me.pk):
            return HttpResponseBadRequest("Only whoever holds the claim can do that.")
        if action == "renew":
            lease = minutes()
            await Task.objects.filter(pk=task.pk).aupdate(lease_until=now + timedelta(minutes=lease))
            await log(task, request, TaskEvent.Kind.RENEWED, f"for {lease_label(lease)}")
        else:
            await Task.objects.filter(pk=task.pk).aupdate(claimed_by=None, lease_until=None)
            await log(task, request, TaskEvent.Kind.RELEASED)
    elif action == "complete":
        if task.done_at is None:
            await Task.objects.filter(pk=task.pk).aupdate(done_at=now, done_by=me, claimed_by=None, lease_until=None)
            await log(task, request, TaskEvent.Kind.COMPLETED)
    elif action == "reopen":
        if task.done_at is not None:
            await Task.objects.filter(pk=task.pk).aupdate(done_at=None, done_by=None)
            await log(task, request, TaskEvent.Kind.REOPENED)
    elif action == "edit":
        updates = {}
        if "title" in request.POST:
            title = clean_title(request.POST["title"])
            if title and title != task.title:
                updates["title"] = title
        if "notes" in request.POST:
            notes = request.POST["notes"].strip()[:20_000]
            if notes != task.notes:
                updates["notes"] = notes
        if updates:
            await Task.objects.filter(pk=task.pk).aupdate(**updates)
            await log(task, request, TaskEvent.Kind.EDITED, "edited " + " and ".join({"title": "the title", "notes": "the notes"}[f] for f in updates))
    elif action in ("label", "unlabel"):
        label = clean_label(request.POST.get("label", ""))
        labels = list(task.labels)
        if action == "label" and label and label not in labels and len(labels) < MAX_LABELS:
            labels.append(label)
            body = f"added the label {label}"
        elif action == "unlabel" and label in labels:
            labels.remove(label)
            body = f"removed the label {label}"
        else:
            body = None
        if body:
            await Task.objects.filter(pk=task.pk).aupdate(labels=labels)
            await log(task, request, TaskEvent.Kind.EDITED, body)
    elif action in ("depend", "undepend"):
        try:
            other = await task_list.tasks.aget(number=int(request.POST.get("on", "")))
        except (ValueError, Task.DoesNotExist):
            return HttpResponseBadRequest("Pick a task from this list.")
        if action == "depend":
            if other.pk == task.pk or other.pk in await waiting_on(task):
                return HttpResponseBadRequest(f"#{other.number} already waits on this task.")
            await task.depends_on.aadd(other)
            await log(task, request, TaskEvent.Kind.EDITED, f"made this wait on #{other.number}")
        else:
            await task.depends_on.aremove(other)
            await log(task, request, TaskEvent.Kind.EDITED, f"stopped this waiting on #{other.number}")
    elif action == "uncomment":
        event = await task.events.filter(pk=request.POST.get("event") or 0, kind=TaskEvent.Kind.COMMENTED).afirst()
        if event is None:
            raise Http404
        if event.actor_id != me.pk and not me.is_admin:
            return HttpResponseForbidden("You can only delete your own replies.")
        await event.adelete()
    elif action == "delete":
        await task.adelete()
        await changed(request, task_list)
        response = HttpResponse()
        response["HX-Trigger"] = f"{TRIGGER}, tether:close-pane"
        return response
    else:
        return HttpResponseBadRequest("Unknown action.")

    await changed(request, task_list)
    if request.POST.get("from") == "list":
        return triggered(HttpResponse())
    task = await get_task(task_list, number)
    return triggered(render(request, "chat/list.html#pane", await pane_context(request, task_list, task)))


def triggered(response: HttpResponse) -> HttpResponse:
    response["HX-Trigger"] = TRIGGER
    return response


def task_url(task_list, task: Task) -> str:
    return reverse("chat:task", kwargs={"slug": task_list.workspace.slug, "doc_id": task_list.public_id, "number": task.number})


# The rail's To-do tab --------------------------------------------------------------------------

TODO_LISTS = 50  # Lists To-do gathers, most recently changed first.


async def workspace_list(workspace, member):
    """The workspace's own list (made the first time anyone opens To-do)."""
    from django.db import IntegrityError as Conflict

    from chat.models import TaskList

    task_list = await TaskList.objects.select_related("workspace").filter(workspace=workspace, is_workspace_list=True).afirst()
    if task_list is None:
        try:
            task_list = await TaskList.objects.acreate(
                workspace=workspace, is_workspace_list=True, title="To-do", created_by=member, updated_by=member
            )
        except Conflict:  # Someone else opened To-do at the same moment.
            task_list = await TaskList.objects.aget(workspace=workspace, is_workspace_list=True)
    task_list.workspace = workspace
    return task_list


async def todo_lists(request: WorkspaceRequest) -> list:
    """
    The lists that concern you, for To-do: the workspace's own first, then standalone lists and
    lists in conversations you're in, most recently changed first, each with `open_count` and
    `can_edit`. (Lists in public channels you haven't joined stay out: open them from the channel.)
    """
    from django.db.models import Count, Q

    from chat.documents import can_edit
    from chat.models import TaskList

    own = await workspace_list(request.workspace, request.member)
    open_tasks = Count("tasks", filter=Q(tasks__done_at=None), distinct=True)
    lists = [
        tl
        async for tl in TaskList.objects.select_related("workspace", "conversation__workspace")
        .filter(workspace=request.workspace)
        .filter(Q(pk=own.pk) | Q(conversation=None) | Q(conversation__memberships__member=request.member, conversation__archived_at=None))
        .annotate(open_count=open_tasks)
        .distinct()
        .order_by("-is_workspace_list", "-updated_at")[:TODO_LISTS]
    ]
    for tl in lists:
        tl.kind = "list"
        tl.can_edit = await can_edit(request.member, tl)
    return lists


async def todo_context(request: WorkspaceRequest) -> dict:
    """The To-do sidebar (chat/shell.html#todo_panel): All tasks, then each list."""
    lists = await todo_lists(request)
    return {"todo_lists": lists, "todo_open": sum(tl.open_count for tl in lists)}


ALL_FILTERS = [("all", "All"), ("mine", "Mine"), *FILTERS[1:]]


@workspace_view
async def todo_home(request: WorkspaceRequest) -> HttpResponse:
    """
    The rail's To-do: All tasks, from every list in todo_lists, grouped by status like a list.
    New tasks go to the workspace's own list. `?list=<id>&task=<number>` opens a task's pane.
    Over htmx (HX-Target: tasks), just the tasks.
    """
    from chat.documents import load_document as load
    from chat.views import SIDEBAR_TAB_KEY, shell_context

    lists = await todo_lists(request)
    context = tasks_context(request, await load_tasks(*lists), ALL_FILTERS)
    await render_texts(request.member, context["tasks"])
    context.update(all_tasks=True, own_list=lists[0])
    if request.htmx and request.headers.get("HX-Target") == "tasks":
        return render(request, "chat/list.html#tasks", context)
    await request.session.aset(SIDEBAR_TAB_KEY, "todo")
    context = {**await shell_context(request), **context}
    number, list_id = request.GET.get("task", ""), request.GET.get("list", "")
    if number.isdigit() and list_id:
        task_list = await load(request, "list", list_id)
        context.update(await pane_context(request, task_list, await get_task(task_list, int(number))))
    return render(request, "chat/todo.html", context)


@workspace_view
async def todo_panel(request: WorkspaceRequest) -> HttpResponse:
    """The To-do sidebar alone (htmx only), re-fetched when any list changes (tether.js)."""
    if not request.htmx:
        raise Http404
    current = request.GET.get("current", "")
    context = {"workspace": request.workspace, "member": request.member, "todo_current": current, **await todo_context(request)}
    return render(request, "chat/shell.html#todo_panel", context)


@require_POST
@workspace_view
async def task_comment(request: WorkspaceRequest, doc_id: str, number: int) -> HttpResponse:
    """
    POST `body`: reply in the task's thread, from the pane's composer, which appends what comes
    back (the reply). Everyone else's open pane re-fetches it from the live event.
    """
    task_list = await load_document(request, "list", doc_id)
    if not task_list.can_edit:
        return forbidden()
    task = await get_task(task_list, number)
    body = request.POST.get("body", "").strip()[:8000]
    if not body:
        return HttpResponseBadRequest("Write something.")
    event = await TaskEvent.objects.acreate(task=task, actor=request.member, kind=TaskEvent.Kind.COMMENTED, body=body)
    event.actor, event.can_delete = request.member, True
    await render_texts(request.member, events=[event])
    await changed(request, task_list)
    context = {"workspace": request.workspace, "member": request.member, "doc": task_list, "task": task, "e": event}
    return triggered(render(request, "chat/list.html#thread_item", context))
