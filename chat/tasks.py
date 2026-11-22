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

from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_POST

from chat.documents import load_document, origin_of, page_context
from chat.markdown import render as render_markdown
from chat.models import Task, TaskEvent
from chat.services import tasks as service
from chat.services.errors import ServiceError, as_response
from chat.services.tasks import (  # noqa: F401  (re-exported: other modules import these from here)
    DEFAULT_LEASE,
    LEASES,
    MAX_LABELS,
    MAX_SHOWN,
    MAX_TASKS,
    MAX_TITLE,
    ORDER,
    clean_label,
    clean_title,
    decorate,
    lease_label,
    load_tasks,
    visible,
    waiting_on,
    with_people,
    with_replies,
)
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view


async def get_task(task_list, number: int) -> Task:
    try:
        return await service.get_task(task_list, number)
    except ServiceError as error:
        raise Http404 from error


# Tells the page to re-fetch its tasks with its current filters (tasks.js), as a live update does.
TRIGGER = "tether:tasks-changed"
FILTERS = [("all", "All"), ("ready", "Ready"), ("claimed", "In progress"), ("blocked", "Blocked"), ("done", "Done")]


# Loading -------------------------------------------------------------------------------------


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


@require_POST
@workspace_view
async def task_new(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
    """POST `body` (the composer's Markdown) or `title`: add a task to the end of the list."""
    task_list = await load_document(request, "list", doc_id)
    try:
        await service.create_task(
            actor=request.member,
            task_list=task_list,
            title=request.POST.get("body") or request.POST.get("title", ""),
            origin=origin_of(request),
        )
    except ServiceError as error:
        return as_response(error)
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
    action, post = request.POST.get("action"), request.POST
    call = {"actor": request.member, "task_list": task_list, "number": number, "origin": origin_of(request)}
    try:
        if action in ("claim", "renew"):
            task = await (service.claim_task if action == "claim" else service.renew_task)(**call, minutes=post.get("minutes", service.DEFAULT_LEASE))
        elif action in ("release", "complete", "reopen"):
            task = await {"release": service.release_task, "complete": service.complete_task, "reopen": service.reopen_task}[action](**call)
        elif action == "edit":
            title = service.clean_title(post["title"]) if "title" in post else None
            task = await service.edit_task(**call, title=title or None, notes=post.get("notes"))
        elif action in ("label", "unlabel"):
            task = await (service.add_label if action == "label" else service.remove_label)(**call, label=post.get("label", ""))
        elif action in ("depend", "undepend"):
            task = await (service.add_dependency if action == "depend" else service.remove_dependency)(**call, on=post.get("on", ""))
        elif action == "uncomment":
            await service.delete_reply(**call, event_id=post.get("event"))
            task = await get_task(task_list, number)
        elif action == "delete":
            await service.delete_task(**call)
            response = HttpResponse()
            response["HX-Trigger"] = f"{TRIGGER}, tether:close-pane"
            return response
        else:
            return HttpResponseBadRequest("Unknown action.")
    except ServiceError as error:
        return as_response(error)
    if post.get("from") == "list":
        return triggered(HttpResponse())
    return triggered(render(request, "chat/list.html#pane", await pane_context(request, task_list, task)))


def triggered(response: HttpResponse) -> HttpResponse:
    response["HX-Trigger"] = TRIGGER
    return response


def task_url(task_list, task: Task) -> str:
    return reverse("chat:task", kwargs={"slug": task_list.workspace.slug, "doc_id": task_list.public_id, "number": task.number})


# The rail's To-do tab --------------------------------------------------------------------------



async def workspace_list(workspace, member):
    """The workspace's own list (made the first time anyone opens To-do)."""
    return await service.workspace_list(workspace, member)


async def todo_lists(request: WorkspaceRequest) -> list:
    """The lists that concern you, for To-do (see chat.services.tasks.todo_lists)."""
    return await service.todo_lists(request.member)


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
    try:
        task = await get_task(task_list, number)
        event = await service.reply_to_task(
            actor=request.member, task_list=task_list, number=number, body=request.POST.get("body", ""), origin=origin_of(request)
        )
    except ServiceError as error:
        return as_response(error)
    event.can_delete = True
    await render_texts(request.member, events=[event])
    context = {"workspace": request.workspace, "member": request.member, "doc": task_list, "task": task, "e": event}
    return triggered(render(request, "chat/list.html#thread_item", context))
