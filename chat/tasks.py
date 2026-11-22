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
# Tells the page to re-fetch its tasks with its current filters (tasks.js), as a live update does.
TRIGGER = "tether:tasks-changed"
FILTERS = [("all", "All"), ("ready", "Ready"), ("claimed", "In progress"), ("blocked", "Blocked"), ("done", "Done")]
# How the list groups tasks, top to bottom.
ORDER = [Task.Status.CLAIMED, Task.Status.READY, Task.Status.BLOCKED, Task.Status.DONE]


def lease_label(minutes: int) -> str:
    return dict(LEASES).get(minutes, f"{minutes} minutes")


def clean_label(text: str) -> str:
    return " ".join(text.split())[:40].strip(" ,")


# Loading -------------------------------------------------------------------------------------


def with_people(qs):
    return qs.select_related("claimed_by", "done_by", "created_by")


async def load_tasks(task_list) -> list[Task]:
    """The list's tasks with their dependencies, each with `status` and `blockers` set."""
    deps = Prefetch("depends_on", queryset=Task.objects.only("id", "number", "title", "done_at"), to_attr="deps")
    tasks = [t async for t in with_people(task_list.tasks.all()).prefetch_related(deps)]
    for t in tasks:
        decorate(t)
    return tasks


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


def visible(tasks: list[Task], show: str, label: str) -> list[Task]:
    shown = [t for t in tasks if (show == "all" or t.status == show) and (not label or label in t.labels)]
    return sorted(shown, key=lambda t: (ORDER.index(t.status), -(t.done_at.timestamp()) if t.done_at else t.number))


def list_url(task_list) -> str:
    return task_list.get_absolute_url()


async def list_context(request: WorkspaceRequest, task_list) -> dict:
    """What the task list (chat/list.html#tasks) needs, with `?show=` and `?label=` applied."""
    tasks = await load_tasks(task_list)
    show = request.GET.get("show", "all")
    show = show if show in dict(FILTERS) else "all"
    label = request.GET.get("label", "")
    counts = {status: sum(t.status == status for t in tasks) for status in Task.Status.values}
    return {
        "workspace": request.workspace,
        "member": request.member,
        "doc": task_list,
        "tasks": visible(tasks, show, label),
        "task_count": len(tasks),
        "counts": counts,
        "filters": FILTERS,
        "show": show,
        "label": label,
        "leases": LEASES,
        "now": timezone.now(),
    }


async def pane_context(request: WorkspaceRequest, task_list, task: Task) -> dict:
    events = [e async for e in task.events.select_related("actor")]
    for e in events:
        if e.kind == TaskEvent.Kind.COMMENTED:
            e.html = render_markdown(e.body)
    dependents = [decorate(t) async for t in with_people(task.dependents.all())]
    # Candidates for "blocked by": any other task that doesn't (even indirectly) wait on this one.
    waiting = await waiting_on(task)
    choices = [t async for t in task_list.tasks.exclude(pk__in=waiting | {task.pk}).exclude(pk__in=[d.pk for d in task.deps]).only("id", "number", "title")]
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
    """POST `title`: add a task to the end of the list. Replies with the tasks."""
    task_list = await load_document(request, "list", doc_id)
    if not task_list.can_edit:
        return forbidden()
    title = " ".join(request.POST.get("title", "").split())[:300]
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
    - depend (`on`: a task number), undepend (`on`); comment (`body`); delete.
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
            title = " ".join(request.POST["title"].split())[:300]
            if title and title != task.title:
                updates["title"] = title
        if "notes" in request.POST:
            notes = request.POST["notes"].strip()[:20_000]
            if notes != task.notes:
                updates["notes"] = notes
        if updates:
            await Task.objects.filter(pk=task.pk).aupdate(**updates)
            await log(task, request, TaskEvent.Kind.EDITED, " and ".join({"title": "the title", "notes": "the notes"}[f] for f in updates))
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
    elif action == "comment":
        body = request.POST.get("body", "").strip()[:8000]
        if not body:
            return HttpResponseBadRequest("Write something.")
        await log(task, request, TaskEvent.Kind.COMMENTED, body)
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

TODO_LISTS = 30  # Lists the sidebar looks at, most recently changed first.
TODO_PER_LIST = 8  # Open tasks shown per list; the rest are "N more".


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


async def todo_context(request: WorkspaceRequest) -> dict:
    """
    The To-do sidebar (chat/shell.html#todo_panel): everything open in the lists that concern
    you, which are the workspace's own list, standalone lists, and lists in conversations you're
    in. First what you've claimed, then each list's open tasks, the workspace list first and the
    rest by latest change. (Lists in public channels you haven't joined stay out: open them from
    the channel.)
    """
    from django.db.models import Q

    from chat.models import TaskList

    own = await workspace_list(request.workspace, request.member)
    lists = [
        tl
        async for tl in TaskList.objects.select_related("workspace", "conversation")
        .filter(workspace=request.workspace)
        .filter(Q(conversation=None) | Q(conversation__memberships__member=request.member, conversation__archived_at=None))
        .exclude(pk=own.pk)
        .distinct()
        .order_by("-updated_at")[:TODO_LISTS]
    ]
    lists.insert(0, own)
    by_id = {tl.pk: tl for tl in lists}
    deps = Prefetch("depends_on", queryset=Task.objects.only("id", "number", "title", "done_at"), to_attr="deps")
    groups = {tl.pk: [] for tl in lists}
    async for t in with_people(Task.objects.filter(task_list_id__in=by_id, done_at=None)).prefetch_related(deps).order_by("number"):
        t.task_list = by_id[t.task_list_id]  # Loaded already; rows link to it.
        groups[t.task_list_id].append(decorate(t))
    me = request.member.pk
    mine = sorted((t for ts in groups.values() for t in ts if t.status == Task.Status.CLAIMED and t.claimed_by_id == me), key=lambda t: t.lease_until)
    sections = []
    for tl in lists:
        rest = [t for t in groups[tl.pk] if not (t.status == Task.Status.CLAIMED and t.claimed_by_id == me)]
        rest.sort(key=lambda t: (ORDER.index(t.status), t.number))
        if rest or tl.pk == own.pk:
            sections.append({"list": tl, "tasks": rest[:TODO_PER_LIST], "more": max(0, len(rest) - TODO_PER_LIST)})
    return {
        "todo_list": own,
        "todo_mine": mine,
        "todo_sections": sections,
        "todo_done": await own.tasks.exclude(done_at=None).acount(),
    }


@workspace_view
async def todo_home(request: WorkspaceRequest) -> HttpResponse:
    """The rail's To-do: the sidebar shows every list's open tasks, and the page opens the workspace's list."""
    from django.shortcuts import redirect

    from chat.views import SIDEBAR_TAB_KEY

    await request.session.aset(SIDEBAR_TAB_KEY, "todo")
    return redirect(await workspace_list(request.workspace, request.member))


@workspace_view
async def todo_panel(request: WorkspaceRequest) -> HttpResponse:
    """The To-do sidebar alone (htmx only), re-fetched when any list changes (tether.js)."""
    if not request.htmx:
        raise Http404
    context = {"workspace": request.workspace, "member": request.member, **await todo_context(request)}
    return render(request, "chat/shell.html#todo_panel", context)
