"""
Reading the event log as an agent: which logged events reach a member, rendered for them.

`chat.events.emit` writes `EventLog` rows (references, not content). `collect()` turns the rows
after a cursor into the JSON that `GET /events` and the stream send (docs/agent-api.md, Events):

1. Filter. An event reaches a member if it isn't their own (`actor_id`, or the token's
   `origin`), isn't meant for someone else (`audience`), is in a conversation they can read
   *now*, and at least one of their subscriptions matches it (`matches`).
2. Name. The hub's kinds become the public ones (`public_kind`). An event that is Activity for
   the member (`activity_for`) is delivered as `mention`, `thread.reply` or `reaction.to_you`
   when a subscription asks for that kind, otherwise as its ordinary kind. One row is one event.
3. Render. What the event is about is loaded for the whole page at once (messages with
   `api.messages_out.serialize_messages`, tasks, documents, conversations and people), so the
   queries don't grow with the number of events. A subject that no longer exists drops the
   event, except deletions, which carry what they need in the row.

Rows are scanned in id order in chunks. The cursor is the id of the last row looked at, so
events that don't concern the agent are skipped for good.
"""

from dataclasses import dataclass
from datetime import timedelta

from chat.models import Activity, Canvas, Drawing, Task, TaskList, Upload
from chat.models import EventLog, Message
from chat.services import tasks as task_service
from chat.services.errors import ServiceError
from django.db.models import Prefetch, Q
from django.utils import timezone
from workspaces.models import Member

from api import subscriptions as subs
from api.conversations_out import ConversationOut, conversations_for, finish
from api.messages_out import _file, serialize_messages
from api.models import Subscription
from api.routers.documents import DocumentListItem
from api.routers.lists import TaskOut, task_out
from api.schemas import MemberOut

SCAN_CHUNK = 200  # Rows looked at per query.
MAX_SCAN = 2000  # Rows looked at per call, so a long quiet stretch of the log can't make one call slow.
RETENTION = timedelta(days=7)

DOC_KINDS = {"canvas": "canvas.updated", "drawing": "drawing.updated", "list": "list.updated"}
LEASE_KINDS = ("task.lease_expiring", "task.lease_expired")
MESSAGE_ROWS = ("message.created", "message.updated", "reaction.changed", "file.shared")
FULL_CONVERSATION = ("conversation.", "member.")


class Gone(ServiceError):
    """The cursor is older than the log: 410."""

    status = 410
    default_code = "cursor_expired"


@dataclass
class Page:
    events: list[dict]
    cursor: int  # The id to pass next time.
    exhausted: bool  # Nothing is left to look at after the cursor (so more events means waiting).


@dataclass
class Candidate:
    row: EventLog
    kind: str  # The public kind it's delivered as.
    base: str  # The public kind of the row itself (differs for mention, thread.reply, reaction.to_you).
    activity: tuple[str, str] | None = None  # (Activity kind, detail) when the member got Activity from it.


class Shim:
    """What the router serializers read from a request: the workspace, and absolute URLs."""

    def __init__(self, workspace, member, base: str):
        self.workspace, self.member, self.base = workspace, member, base.rstrip("/")

    def build_absolute_uri(self, path: str = "") -> str:
        return self.base + path


# Cursor -----------------------------------------------------------------------------------------


async def latest_id(workspace_id: int) -> int:
    return await EventLog.objects.filter(workspace_id=workspace_id).order_by("-id").values_list("id", flat=True).afirst() or 0


async def check_cursor(workspace_id: int, cursor: int) -> None:
    """
    Raise `Gone` if the cursor is from before what the log keeps. Cursors are ids of this
    workspace's rows (or 0, "from the start"), so one below the oldest row left was pruned
    (or never existed): the agent must re-sync through the normal endpoints.
    """
    if cursor <= 0:
        return
    oldest = await EventLog.objects.filter(workspace_id=workspace_id).order_by("id").values_list("id", flat=True).afirst()
    if oldest is not None and cursor < oldest:
        raise Gone(
            f"Events before {oldest} are no longer kept (the log keeps {RETENTION.days} days). Read the current state "
            "through the normal endpoints and start again without a cursor.",
            data={"oldest": str(oldest)},
        )


# Matching ---------------------------------------------------------------------------------------


def public_kind(row: EventLog) -> str | None:
    """The public name of a logged event, or None for one agents don't get."""
    if row.kind == "reaction.changed":
        return "reaction.added" if row.payload.get("added") else "reaction.removed"
    if row.kind == "doc.updated":
        return DOC_KINDS.get(row.payload.get("kind"))
    return row.kind if row.kind in subs.KINDS else None


def in_scope(sub: Subscription, row: EventLog, conversation, member: Member) -> bool:
    if sub.scope == Subscription.Scope.ALL:
        return True
    if not row.conversation_id:
        return False  # Not in a conversation: only "all" covers it.
    if conversation is None:  # A deleted conversation: all that's left is what the row says.
        if sub.scope == Subscription.Scope.CONVERSATIONS:
            return row.payload.get("id") in sub.conversation_ids
        return sub.scope == Subscription.Scope.JOINED and member.pk in row.audience
    if sub.scope == Subscription.Scope.CONVERSATIONS:
        return conversation.public_id in sub.conversation_ids
    if conversation.my_membership is None:
        return False
    return sub.scope == Subscription.Scope.JOINED or not conversation.is_channel


def matches(sub: Subscription, kind: str, row: EventLog, conversation, member: Member, mentioned: bool) -> bool:
    """Whether `sub` wants this event, delivered as `kind` (the checks every event passes are made before)."""
    if not subs.matches_kind(sub.kinds, kind) or not in_scope(sub, row, conversation, member):
        return False
    if sub.mentions_only and kind.startswith("message.") and not mentioned:
        return False
    if sub.mine_only and kind.startswith("task."):
        concerned = row.payload.get("concerned")
        return member.pk in (concerned if concerned is not None else row.audience)
    return True


async def select(rows: list[EventLog], member: Member, origin: str, subscriptions: list[Subscription], room: int) -> tuple[list[Candidate], int, dict]:
    """
    The events among `rows` that reach `member`, at most `room`. Returns them, the id of the
    last row looked at (rows after it weren't), and the conversations that were loaded.
    """
    conversation_ids = {r.conversation_id for r in rows if r.conversation_id}
    conversations = {c.pk: c async for c in conversations_for(member).filter(pk__in=conversation_ids)} if conversation_ids else {}
    wants_mentions = any(s.mentions_only for s in subscriptions)
    activity_for = {
        r.message_id
        for r in rows
        if r.message_id and (member.pk in r.activity_for or (wants_mentions and r.kind.startswith("message.")))
    }
    activity: dict[int, tuple[str, str]] = {}
    if activity_for:
        found = Activity.objects.filter(recipient=member, message_id__in=activity_for, kind__in=[Activity.Kind.MENTION, Activity.Kind.REPLY])
        async for a in found.order_by("id"):
            activity[a.message_id] = (a.kind, a.detail)

    chosen: list[Candidate] = []
    last = rows[-1].pk
    for row in rows:
        candidate = _classify(row, member, origin, subscriptions, conversations, activity)
        if candidate:
            chosen.append(candidate)
            if len(chosen) == room:
                last = row.pk
                break
    return chosen, last, conversations


def _classify(row, member, origin, subscriptions, conversations, activity) -> Candidate | None:
    if row.actor_id == member.pk or (origin and row.origin == origin):
        return None  # Their own doing.
    if row.audience and member.pk not in row.audience:
        return None
    base = public_kind(row)
    if base is None:
        return None
    conversation = conversations.get(row.conversation_id) if row.conversation_id else None
    if row.conversation_id and conversation is None and base != "conversation.deleted":
        return None  # Can't read it (any more), or it's gone.
    got = activity.get(row.message_id) if row.message_id else None
    mentioned = bool(got and got[0] == Activity.Kind.MENTION)
    derived = None
    if member.pk in row.activity_for:
        if row.kind == "message.created" and got:
            derived = "mention" if mentioned else "thread.reply"
        elif row.kind == "reaction.changed" and row.payload.get("added"):
            derived = "reaction.to_you"
    for kind in (derived, base):
        if kind and any(matches(s, kind, row, conversation, member, mentioned) for s in subscriptions):
            return Candidate(row, kind, base, got if kind == derived else None)
    return None


# Rendering --------------------------------------------------------------------------------------


def ref(conversation) -> dict:
    return {
        "id": conversation.public_id,
        "kind": conversation.kind,
        "name": conversation.name if conversation.is_channel else None,
        "is_private": conversation.is_private,
    }


async def render(candidates: list[Candidate], member: Member, conversations: dict, base_url: str) -> list[dict]:
    """The JSON for each candidate, in order. Events whose subject is gone are left out."""
    if not candidates:
        return []
    shim = Shim(member.workspace, member, base_url)
    rows = [c.row for c in candidates]

    message_ids = {r.message_id for c in candidates for r in [c.row] if r.message_id and r.kind != "message.deleted"}
    messages = {}
    if message_ids:
        found = [m async for m in Message.objects.select_related("author", "parent", "conversation__workspace").filter(pk__in=message_ids)]
        messages = dict(zip((m.pk for m in found), await serialize_messages(found, member, base_url), strict=True))
    uploads = {u.pk: u async for u in Upload.objects.filter(pk__in={r.payload.get("upload") for r in rows if r.kind == "file.shared"})}

    member_ids = {r.actor_id for r in rows if r.actor_id} | {r.payload["member_id"] for r in rows if r.kind.startswith("member.")}
    people = {m.pk: m async for m in Member.objects.filter(pk__in=member_ids, workspace_id=member.workspace_id)} if member_ids else {}

    full = [conversations[r.conversation_id] for r in rows if r.kind.startswith(FULL_CONVERSATION) and r.conversation_id in conversations]
    if full:
        await finish(full, member)

    docs = await _documents([r for r in rows if r.kind == "doc.updated"], member, shim)
    tasks = await _tasks([r for r in rows if r.kind.startswith("task.") and r.kind != "task.deleted"], member, shim)

    out = []
    for c in candidates:
        row = c.row
        conversation = conversations.get(row.conversation_id) if row.conversation_id else None
        event = {
            "id": str(row.pk),
            "kind": c.kind,
            "created_at": row.created_at.isoformat(),
            "conversation": _conversation_json(row, conversation),
            "actor": _person(people.get(row.actor_id)),
        }
        if c.kind != c.base:
            event["source_kind"] = c.base
        if c.activity:
            event["activity"] = {"kind": c.activity[0], "detail": c.activity[1]}
        if not _add_subject(event, c, messages, uploads, people, docs, tasks, shim):
            continue
        out.append(event)
    return out


def _conversation_json(row: EventLog, conversation) -> dict | None:
    if conversation is not None:
        if row.kind.startswith(FULL_CONVERSATION):
            return ConversationOut.from_orm(conversation).model_dump(mode="json")
        return ref(conversation)
    if row.kind == "conversation.deleted":
        return {"id": row.payload.get("id"), "kind": "channel", "name": row.payload.get("name"), "is_private": row.payload.get("is_private", False)}
    return None


def _person(m: Member | None) -> dict | None:
    return {"id": m.pk, "name": m.display_name, "kind": m.kind} if m else None


def _add_subject(event: dict, c: Candidate, messages, uploads, people, docs, tasks, shim) -> bool:
    """Put what the event is about into `event`. False if that's gone."""
    row, kind = c.row, c.kind
    if row.kind == "message.deleted":
        event["message"] = {"ts": row.payload.get("ts"), "thread_ts": row.payload.get("thread_ts"), "deleted": True}
    elif row.kind in MESSAGE_ROWS:
        message = messages.get(row.message_id)
        if message is None:
            return False
        event["message"] = message
        if row.kind == "reaction.changed":
            event["reaction"] = {"emoji": row.payload.get("emoji"), "member": row.payload.get("member")}
        elif row.kind == "file.shared":
            upload = uploads.get(row.payload.get("upload"))
            if upload is None:
                return False
            event["file"] = _file(upload, shim.base)
    elif row.kind.startswith("member."):
        person = people.get(row.payload.get("member_id"))
        event["member"] = MemberOut.from_orm(person).model_dump(mode="json") if person else {"id": row.payload.get("member_id")}
    elif row.kind == "doc.updated":
        document = docs.get((row.payload.get("kind"), row.payload.get("id")))
        if document is None:
            return False
        event["document"] = document
    elif row.kind == "document.deleted":
        event["document"] = {k: row.payload.get(k) for k in ("kind", "id", "title")}
    elif row.kind == "task.deleted":
        event["task"] = {"list": row.payload.get("list"), "number": row.payload.get("number"), "deleted": True}
    elif row.kind.startswith("task."):
        found = tasks.get((row.payload.get("list"), row.payload.get("number")))
        if found is None:
            return False
        task, task_json = found
        if kind in LEASE_KINDS:
            # Stale if the lease was renewed (a new lease_until), released, completed or taken since.
            holder = row.audience[0] if row.audience else None
            if task.claimed_by_id != holder or task.done_at or not task.lease_until or task.lease_until.isoformat() != row.payload.get("lease_until"):
                return False
            event["lease_until"] = row.payload.get("lease_until")
            event["renew_url"] = row.payload.get("renew_url")
        event["task"] = task_json
    elif row.kind == "tabs.changed":
        pass
    return True


async def _documents(rows: list[EventLog], member: Member, shim: Shim) -> dict:
    """(kind, id) -> the document summary (`DocumentListItem`), for the documents that still exist."""
    out = {}
    for kind, model in (("canvas", Canvas), ("drawing", Drawing), ("list", TaskList)):
        ids = {r.payload.get("id") for r in rows if r.payload.get("kind") == kind}
        if not ids:
            continue
        async for doc in model.objects.select_related("workspace", "conversation", "updated_by").filter(workspace_id=member.workspace_id, public_id__in=ids):
            doc.kind = kind
            out[(kind, doc.public_id)] = DocumentListItem.model_validate(doc, context={"request": shim}).model_dump(mode="json")
    return out


async def _tasks(rows: list[EventLog], member: Member, shim: Shim) -> dict:
    """(list id, number) -> (the Task, its JSON as `GET /lists/{id}/tasks/{n}` shows it), in two queries plus the dependencies'."""
    refs = {(r.payload.get("list"), r.payload.get("number")) for r in rows}
    if not refs:
        return {}
    lists = {
        tl.public_id: tl
        async for tl in TaskList.objects.select_related("workspace", "conversation").filter(workspace_id=member.workspace_id, public_id__in={l for l, _ in refs})
    }
    by_pk = {tl.pk: tl for tl in lists.values()}
    wanted = Q(pk__in=[])
    for list_id, number in refs:
        if list_id in lists:
            wanted |= Q(task_list=lists[list_id], number=number)
    deps = Prefetch("depends_on", queryset=Task.objects.only("id", "number", "title", "done_at"), to_attr="deps")
    out = {}
    async for task in task_service.with_replies(task_service.with_people(Task.objects.filter(wanted))).prefetch_related(deps):
        task.task_list = by_pk[task.task_list_id]
        task_service.decorate(task)
        out[(task.task_list.public_id, task.number)] = (task, TaskOut.model_validate(task_out(shim, task, task.task_list)).model_dump(mode="json"))
    return out


# Collecting -------------------------------------------------------------------------------------


async def collect(member: Member, origin: str, base_url: str, after: int, limit: int) -> Page:
    """
    Up to `limit` events for `member` after the log id `after`, rendered, and the cursor to
    continue from. `exhausted` means the log has nothing more after that cursor right now.
    """
    subscriptions = [s async for s in Subscription.objects.filter(member=member)]
    cursor, events, scanned = after, [], 0
    while len(events) < limit and scanned < MAX_SCAN:
        rows = [r async for r in EventLog.objects.filter(workspace_id=member.workspace_id, id__gt=cursor).order_by("id")[:SCAN_CHUNK]]
        if not rows:
            return Page(events, cursor, True)
        scanned += len(rows)
        if subscriptions:
            chosen, last, conversations = await select(rows, member, origin, subscriptions, limit - len(events))
            events += await render(chosen, member, conversations, base_url)
        else:
            last = rows[-1].pk
        cursor = last
        if len(rows) < SCAN_CHUNK and cursor == rows[-1].pk:
            return Page(events, cursor, True)
    return Page(events, cursor, False)


# Live kinds ---------------------------------------------------------------------------------------


async def typing_events(member: Member, origin: str, events) -> list[dict]:
    """
    The `typing` signals among hub events (chat.live.Event) that reach `member`: not their own,
    in a conversation they can read now, and matched by a subscription that names `typing` and
    whose scope covers the conversation. They aren't logged, so they have no id and no cursor:
    only a listening stream or long poll gets them.
    """
    typing = [e for e in events if e.kind == "typing" and e.actor_id != member.pk and not (origin and e.origin == origin)]
    if not typing:
        return []
    subscriptions = [s async for s in Subscription.objects.filter(member=member) if "typing" in s.kinds]
    if not subscriptions:
        return []
    conversations = {c.pk: c async for c in conversations_for(member).filter(pk__in={e.conversation_id for e in typing})}
    out = []
    for e in typing:
        conversation = conversations.get(e.conversation_id)
        if conversation is None or not any(subs.matches_kind(s.kinds, "typing") and in_scope(s, e, conversation, member) for s in subscriptions):
            continue
        payload = e.payload or {}
        out.append({
            "id": None,
            "kind": "typing",
            "created_at": timezone.now().isoformat(),
            "conversation": ref(conversation),
            "actor": payload.get("member"),
            "thread_ts": payload.get("thread_ts"),
            "typing": payload.get("typing", False),
            "seconds": payload.get("seconds", 0),
        })
    return out


def parse_cursor(value) -> int:
    """A cursor as an agent sends it: the id of a log row, as text."""
    from chat.services.errors import Invalid

    try:
        cursor = int(str(value).strip())
    except ValueError:
        cursor = -1
    if cursor < 0 or cursor > 2**62:
        raise Invalid("That cursor isn't valid. Use the `cursor` an events call returned.", code="invalid_cursor")
    return cursor
