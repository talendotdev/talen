import asyncio
import json
from datetime import timedelta

from asgiref.sync import sync_to_async
from chat import scheduler
from chat.events import signal
from chat.models import Conversation, ConversationMember, EventLog, Message, Task
from chat.services import channels, documents, get_or_create_dm, messages, tasks
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from api import feed, tokens
from api.tests.test_conversations import ConversationTestCase


class EventTestCase(ConversationTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for member in (cls.bob_member, cls.carol_member):
            ConversationMember.objects.get_or_create(conversation=cls.general, member=member)

    async def start(self, raw=None):
        """The cursor of "now" (what a call without one returns)."""
        return (await self.get("/events", raw=raw)).json()["cursor"]

    async def events(self, cursor, wait=0, raw=None, limit=None):
        query = f"/events?cursor={cursor}&wait={wait}" + (f"&limit={limit}" if limit else "")
        response = await self.get(query, raw=raw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    async def kinds(self, cursor, **kwargs):
        body = await self.events(cursor, **kwargs)
        return [e["kind"] for e in body["events"]], body

    async def fetch_message(self, message):
        return await Message.objects.select_related("author", "parent", "conversation__workspace").aget(pk=message.pk)

    async def count_queries(self, awaitable) -> dict:
        """The result of an awaitable and the queries it made (the capture context is sync, so enter it in the DB thread)."""
        context = CaptureQueriesContext(connection)
        await sync_to_async(context.__enter__)()
        try:
            result = await awaitable
        finally:
            await sync_to_async(context.__exit__)(None, None, None)
        return {"result": result, "queries": list(context.captured_queries)}

    async def dm(self):
        return await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)

    async def subscribe(self, **body):
        response = await self.post("/subscriptions", body)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()


class PollTests(EventTestCase):
    async def test_without_a_cursor_you_get_the_latest_one_and_no_history(self):
        await self.say(await self.dm(), "old news")
        body = (await self.get("/events")).json()
        self.assertEqual(body["events"], [])
        self.assertEqual(body["cursor"], str((await EventLog.objects.order_by("-id").afirst()).pk))
        self.assertEqual((await self.events(body["cursor"]))["events"], [])

    async def test_catching_up_after_being_offline(self):
        cursor = await self.start()
        dm = await self.dm()
        await self.say(dm, "are you there?")
        await self.say(self.general, "chatter nobody asked for")
        await self.say(self.general, f"hey <@{self.agent.pk}>, look")
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["message.created", "mention"])
        first, second = body["events"]
        self.assertEqual(first["conversation"]["id"], dm.public_id)
        self.assertEqual(first["actor"], {"id": self.bob_member.pk, "name": "Bob", "kind": "human"})
        self.assertEqual(first["message"]["body"], "are you there?")
        self.assertEqual(second["message"]["body"], f"hey <@{self.agent.pk}>, look")
        self.assertEqual((second["source_kind"], second["activity"]), ("message.created", {"kind": "mention", "detail": ""}))
        self.assertEqual((second["conversation"]["name"], second["conversation"]["is_private"]), ("general", False))
        self.assertTrue(first["id"].isdigit() and int(first["id"]) < int(second["id"]))
        # The cursor is the last row looked at: asking again from it is quiet, and so is asking from the first event.
        self.assertEqual((await self.events(body["cursor"]))["events"], [])
        again = await self.events(first["id"])
        self.assertEqual([e["id"] for e in again["events"]], [second["id"]])

    async def test_limit_pages_through_events(self):
        cursor = await self.start()
        dm = await self.dm()
        for i in range(5):
            await self.say(dm, f"m{i}")
        seen = []
        for _ in range(5):
            body = await self.events(cursor, limit=2)
            seen += [e["message"]["body"] for e in body["events"]]
            cursor = body["cursor"]
        self.assertEqual(seen, [f"m{i}" for i in range(5)])

    async def test_your_own_changes_are_not_sent_back(self):
        cursor = await self.start()
        dm = await self.dm()
        sent = await self.post(f"/conversations/{dm.public_id}/messages", {"body": "from me"})
        self.assertEqual(sent.status_code, 201)
        await self.put(f"/conversations/{dm.public_id}/messages/{sent.json()['ts']}/reactions/%F0%9F%91%8D", None)
        kinds, _ = await self.kinds(cursor)
        self.assertEqual(kinds, [])
        await self.say(dm, "and a reply")
        kinds, _ = await self.kinds(cursor)
        self.assertEqual(kinds, ["message.created"])

    async def test_a_long_poll_wakes_when_something_arrives(self):
        cursor = await self.start()
        dm = await self.dm()
        poll = asyncio.create_task(self.get(f"/events?cursor={cursor}&wait=10"))
        await asyncio.sleep(0.3)
        self.assertFalse(poll.done())
        await self.say(self.general, "not for you")
        await asyncio.sleep(0.1)
        self.assertFalse(poll.done())  # Woken, found nothing for it, went back to waiting.
        await self.say(dm, "wake up")
        response = await asyncio.wait_for(poll, 3)
        self.assertEqual([e["message"]["body"] for e in response.json()["events"]], ["wake up"])

    async def test_waiting_times_out_with_a_cursor(self):
        cursor = await self.start()
        started = asyncio.get_running_loop().time()
        body = await self.events(cursor, wait=1)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.9)
        self.assertEqual(body["events"], [])
        self.assertEqual(body["cursor"], cursor)

    async def test_cursor_moves_past_events_that_arent_for_you(self):
        cursor = await self.start()
        await self.say(self.general, "chatter")
        body = await self.events(cursor)
        self.assertEqual(body["events"], [])
        self.assertGreater(int(body["cursor"]), int(cursor))

    async def test_expired_and_invalid_cursors(self):
        await self.say(self.general, "one")
        await self.say(self.general, "two")
        first, second = [r async for r in EventLog.objects.order_by("id")[:2]]
        await EventLog.objects.filter(pk=first.pk).adelete()
        error = self.error(await self.get(f"/events?cursor={first.pk}"), 410, "cursor_expired")
        self.assertEqual(error["oldest"], str(second.pk))
        self.assertEqual((await self.get(f"/events?cursor={second.pk}")).status_code, 200)
        self.assertEqual((await self.get("/events?cursor=0")).status_code, 200)  # From the start of what's kept.
        self.error(await self.get("/events?cursor=abc"), 400, "invalid_cursor")
        self.error(await self.get("/events?cursor=-1"), 400, "invalid_cursor")
        self.error(await self.get("/events?cursor=1&wait=26"), 400, "invalid")

    async def test_requires_a_token_and_other_workspaces_are_invisible(self):
        self.error(await self.async_client.get("/api/v1/events"), 401, "unauthorized")
        cursor = await self.start()
        general = await Conversation.objects.select_related("workspace").aget(workspace=self.other_workspace, name="general")
        await messages.send_message(actor=self.other_owner, conversation=general, body=f"<@{self.agent.pk}> <!channel>")
        self.assertEqual((await self.events(cursor))["events"], [])


class VisibilityTests(EventTestCase):
    async def test_a_private_channel_goes_quiet_when_you_leave(self):
        secret = await self.make_channel("secret", private=True, members=[self.agent, self.owner])
        await self.subscribe(kinds=["message.*"], scope="joined")
        cursor = await self.start()
        await self.say(secret, "inside")
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["message.created"])
        await channels.leave_channel(actor=self.agent, channel=secret)
        await self.say(secret, "after you left")
        await channels.add_members(actor=self.bob_member, channel=secret, member_ids=[self.carol_member.pk])
        # Even a subscription to "everything" can't see what isn't readable any more.
        await self.subscribe(kinds=["*"], scope="all")
        kinds, _ = await self.kinds(body["cursor"])
        self.assertEqual(kinds, [])

    async def test_catching_up_never_shows_what_you_cant_read(self):
        await self.subscribe(kinds=["*"], scope="all")
        cursor = await self.start()
        secret = await self.make_channel("secret", private=True, members=[self.owner])
        await self.say(secret, "classified")
        await self.say(secret, f"<@{self.agent.pk}> not you, you can't read this")
        dm = await sync_to_async(get_or_create_dm)(self.bob_member, self.owner)
        await self.say(dm, "private chat")
        kinds, _ = await self.kinds(cursor)
        self.assertEqual(kinds, [])

    async def test_mention_reaches_you_but_chatter_needs_a_subscription(self):
        other = await self.make_channel("dev", members=[self.agent])
        cursor = await self.start()
        await self.say(other, "unrelated chatter")
        await self.say(other, f"<@{self.agent.pk}> ping")
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["mention"])
        sub = await self.subscribe(kinds=["message.*"], scope="conversations", conversations=[other.public_id])
        await self.say(other, "now it shows")
        await self.say(self.general, "but not this")
        kinds, body = await self.kinds(body["cursor"])
        self.assertEqual(kinds, ["message.created"])
        self.assertEqual(body["events"][0]["message"]["body"], "now it shows")
        # Mentions only: the other message is filtered, the mention comes through as a message.
        await self.patch(f"/subscriptions/{sub['id']}", {"mentions_only": True})
        await self.say(other, "quiet again")
        await self.say(other, f"<@{self.agent.pk}> again")
        kinds, _ = await self.kinds(body["cursor"])
        self.assertEqual(kinds, ["mention"])  # The default subscription's kind wins for a mention.

    async def test_channel_mentions_and_thread_replies_and_reactions_to_you(self):
        cursor = await self.start()
        await self.say(self.general, "<!channel> standup")
        mine = await self.say(self.general, "my question", actor=self.agent)
        thread_message = await self.fetch_message(mine)
        await self.say(self.general, "an answer", parent=thread_message)
        await messages.add_reaction(actor=self.bob_member, message=thread_message, emoji="👍")
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["mention", "thread.reply", "reaction.to_you"])
        self.assertEqual(body["events"][0]["activity"], {"kind": "mention", "detail": "channel"})
        self.assertEqual(body["events"][1]["message"]["thread_ts"], mine.ts)
        self.assertEqual(body["events"][2]["reaction"], {"emoji": "👍", "member": self.bob_member.pk})
        self.assertEqual(body["events"][2]["message"]["reactions"][0]["emoji"], "👍")
        # Taking the reaction back is a plain reaction.removed, which the default subscription doesn't ask for.
        await messages.remove_reaction(actor=self.bob_member, message=thread_message, emoji="👍")
        self.assertEqual((await self.events(body["cursor"]))["events"], [])
        await self.subscribe(kinds=["reaction.*"], scope="all")
        await messages.add_reaction(actor=self.bob_member, message=thread_message, emoji="🎉")
        kinds, _ = await self.kinds(body["cursor"])
        self.assertEqual(kinds, ["reaction.removed", "reaction.to_you"])

    async def test_deleted_messages_still_arrive_as_references(self):
        await self.subscribe(kinds=["message.*"], scope="all")
        cursor = await self.start()
        sent = await self.say(self.general, "oops")
        await messages.delete_message(actor=self.bob_member, message=await self.fetch_message(sent))
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["message.deleted"])  # The created event's message is gone, so it's dropped.
        event = body["events"][0]
        self.assertEqual(event["message"], {"ts": sent.ts, "thread_ts": None, "deleted": True})
        self.assertEqual(event["conversation"]["id"], self.general.public_id)

    async def test_deleted_reply_names_its_thread(self):
        await self.subscribe(kinds=["message.deleted"], scope="all")
        parent = await self.say(self.general, "thread")
        reply = await self.say(self.general, "reply", parent=await self.fetch_message(parent))
        cursor = await self.start()
        await messages.delete_message(actor=self.bob_member, message=await self.fetch_message(reply))
        _, body = await self.kinds(cursor)
        self.assertEqual(body["events"][0]["message"]["thread_ts"], parent.ts)

    async def test_edits_and_file_and_updates_are_message_events(self):
        await self.subscribe(kinds=["message.updated"], scope="all")
        sent = await self.say(self.general, "first")
        cursor = await self.start()
        await messages.edit_message(actor=self.bob_member, message=await self.fetch_message(sent), body="second")
        _, body = await self.kinds(cursor)
        self.assertEqual((body["events"][0]["kind"], body["events"][0]["message"]["body"]), ("message.updated", "second"))


class DeliveryShapeTests(EventTestCase):
    async def test_a_page_of_events_costs_the_same_queries_whatever_its_size(self):
        await self.subscribe(kinds=["message.*"], scope="all")
        cursor = await self.start()
        await self.say(self.general, "one")
        await self.say(self.general, "two")
        few = await self.count_queries(feed.collect(self.agent, "", "http://testserver", int(cursor), 50))
        for i in range(8):
            await self.say(self.general, f"more {i}", parent=None)
        many = await self.count_queries(feed.collect(self.agent, "", "http://testserver", int(cursor), 50))
        self.assertEqual((len(few["result"].events), len(many["result"].events)), (2, 10))
        self.assertEqual(len(few["queries"]), len(many["queries"]))

    async def test_conversation_and_member_events(self):
        await self.subscribe(kinds=["conversation.*", "member.*"], scope="all")
        cursor = await self.start()
        channel = await self.make_channel("launch")
        await channels.join_channel(actor=self.carol_member, channel=channel)
        await channels.update_channel(actor=self.bob_member, channel=channel, topic="Ship it")
        await channels.set_archived(actor=self.bob_member, channel=channel, archived=True)
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["conversation.created", "member.joined", "conversation.updated", "conversation.archived"])
        created, joined, updated, archived = body["events"]
        self.assertEqual((created["conversation"]["name"], created["conversation"]["is_member"], created["conversation"]["member_count"]), ("launch", False, 2))
        self.assertEqual((joined["member"]["id"], joined["member"]["name"]), (self.carol_member.pk, "Carol"))
        self.assertEqual(updated["conversation"]["topic"], "Ship it")
        self.assertTrue(archived["conversation"]["archived"])
        await channels.delete_channel(actor=self.bob_member, channel=channel)
        kinds, body = await self.kinds(body["cursor"])
        self.assertEqual(kinds, ["conversation.deleted"])
        self.assertEqual(body["events"][0]["conversation"], {"id": channel.public_id, "kind": "channel", "name": "launch", "is_private": False})

    async def test_deleting_a_private_channel_only_tells_its_members(self):
        await self.subscribe(kinds=["conversation.*"], scope="all")
        secret = await self.make_channel("hush", private=True, members=[self.owner])
        inside = await self.make_channel("inner", private=True, members=[self.agent])
        cursor = await self.start()
        await channels.delete_channel(actor=self.bob_member, channel=secret)
        await channels.delete_channel(actor=self.bob_member, channel=inside)
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["conversation.deleted"])
        self.assertEqual(body["events"][0]["conversation"]["id"], inside.public_id)

    async def test_being_added_to_a_private_channel(self):
        await self.subscribe(kinds=["member.joined"], scope="all")
        secret = await self.make_channel("hush", private=True, members=[self.owner])
        cursor = await self.start()
        await channels.add_members(actor=self.bob_member, channel=secret, member_ids=[self.agent.pk])
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["member.joined"])
        self.assertTrue(body["events"][0]["conversation"]["is_member"])

    async def test_document_events(self):
        await self.subscribe(kinds=["canvas.updated", "document.deleted", "tabs.changed", "list.updated"], scope="all")
        cursor = await self.start()
        canvas = await documents.create_document(actor=self.bob_member, kind="canvas", title="Plan", conversation=self.general, pin=True)
        await documents.save_canvas(actor=self.bob_member, doc=canvas, body="# Plan", version=canvas.version)
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["tabs.changed", "canvas.updated"])
        updated = body["events"][1]
        self.assertEqual((updated["document"]["kind"], updated["document"]["title"], updated["document"]["version"]), ("canvas", "Plan", 2))
        self.assertEqual(updated["document"]["conversation"], self.general.public_id)
        self.assertEqual(body["events"][0]["conversation"]["id"], self.general.public_id)
        await documents.delete_document(actor=self.bob_member, doc=canvas)
        kinds, body = await self.kinds(cursor)  # The canvas is gone now, so its update has nothing left to show.
        self.assertEqual(kinds, ["tabs.changed", "document.deleted", "tabs.changed"])
        self.assertEqual(body["events"][1]["document"], {"kind": "canvas", "id": canvas.public_id, "title": "Plan"})

    async def test_file_shared_events(self):
        from chat.models import Upload

        await self.subscribe(kinds=["file.shared"], scope="all")
        cursor = await self.start()
        upload = await Upload.objects.acreate(
            workspace=self.workspace, conversation=self.general, uploaded_by=self.bob_member, name="plot.png", size=3, content_type="image/png", file="uploads/x.png"
        )
        await messages.send_message(actor=self.bob_member, conversation=self.general, body="see", upload_ids=[upload.pk])
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["file.shared"])
        self.assertEqual((body["events"][0]["file"]["name"], body["events"][0]["message"]["body"]), ("plot.png", "see"))
        self.assertEqual(body["events"][0]["file"]["url"], f"http://testserver/api/v1/files/{upload.pk}/content")


class TaskEventTests(EventTestCase):
    async def make_task(self, creator, title="Write docs"):
        task_list = await tasks.create_list(actor=creator, title="Sprint", conversation=self.general)
        return task_list, await tasks.create_task(actor=creator, task_list=task_list, title=title)

    async def test_default_subscription_follows_tasks_you_created_or_hold(self):
        cursor = await self.start()
        task_list, mine = await self.make_task(self.agent)
        theirs_list, theirs = await self.make_task(self.bob_member, "Bob's own")
        await tasks.claim_task(actor=self.bob_member, task_list=task_list, number=mine.number)
        await tasks.reply_to_task(actor=self.bob_member, task_list=task_list, number=mine.number, body="on it")
        await tasks.complete_task(actor=self.bob_member, task_list=task_list, number=mine.number)
        await tasks.reopen_task(actor=self.bob_member, task_list=task_list, number=mine.number)
        await tasks.edit_task(actor=self.bob_member, task_list=task_list, number=mine.number, title="Write more docs")
        await tasks.delete_task(actor=self.bob_member, task_list=theirs_list, number=theirs.number)  # Not hers: nothing.
        other_list, other = await self.make_task(self.agent, "Doomed")
        await tasks.delete_task(actor=self.bob_member, task_list=other_list, number=other.number)
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["task.claimed", "task.replied", "task.completed", "task.reopened", "task.updated", "task.deleted"])
        # (The agent's other task, created and deleted since, has only its deletion left to tell.)
        claimed = body["events"][0]
        # The task is shown as it is when you read the event (here, reopened since).
        self.assertEqual((claimed["task"]["list"], claimed["task"]["number"], claimed["task"]["status"]), (task_list.public_id, mine.number, "ready"))
        self.assertEqual(claimed["task"]["reply_count"], 1)
        self.assertEqual(claimed["conversation"]["id"], self.general.public_id)
        self.assertEqual(body["events"][5]["task"], {"list": other_list.public_id, "number": other.number, "deleted": True})

    async def test_subscribing_to_every_task_event(self):
        await self.subscribe(kinds=["task.created", "task.released"], scope="all")
        cursor = await self.start()
        task_list, task = await self.make_task(self.bob_member)
        await tasks.claim_task(actor=self.bob_member, task_list=task_list, number=task.number)
        await tasks.release_task(actor=self.bob_member, task_list=task_list, number=task.number)
        kinds, _ = await self.kinds(cursor)
        self.assertEqual(kinds, ["task.created", "task.released"])

    async def test_standalone_lists_have_no_conversation(self):
        await self.subscribe(kinds=["task.created", "list.updated"], scope="all")
        cursor = await self.start()
        task_list = await tasks.create_list(actor=self.bob_member, title="Loose")
        await tasks.create_task(actor=self.bob_member, task_list=task_list, title="x")
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["list.updated", "task.created"])
        self.assertIsNone(body["events"][1]["conversation"])
        # "joined" and "conversations" scopes don't cover events outside conversations.
        await self.subscribe(kinds=["*"], scope="joined")

    async def lease_ready(self, holder_raw=None):
        task_list = await tasks.create_list(actor=self.agent, title="Leases", conversation=self.general)
        task = await tasks.create_task(actor=self.agent, task_list=task_list, title="Long job")
        await tasks.claim_task(actor=self.agent, task_list=task_list, number=task.number, minutes=30)
        row = await Task.objects.aget(task_list=task_list, number=task.number)
        return task_list, row

    async def test_lease_warnings_go_only_to_the_holder(self):
        helper, helper_raw = await sync_to_async(self.new_agent)("Helper2")
        await self.post("/subscriptions", {"kinds": ["task.lease_*"], "scope": "all"}, raw=helper_raw)
        cursor, helper_cursor = await self.start(), await self.start(helper_raw)
        task_list, task = await self.lease_ready()
        await scheduler.tick(task.lease_until - timedelta(minutes=2))
        kinds, body = await self.kinds(cursor)
        self.assertEqual(kinds, ["task.lease_expiring"])
        event = body["events"][0]
        self.assertEqual(event["task"]["number"], task.number)
        self.assertEqual(event["lease_until"], task.lease_until.isoformat())
        self.assertEqual(event["renew_url"], f"/api/v1/lists/{task_list.public_id}/tasks/{task.number}/renew")
        self.assertIsNone(event["actor"])
        kinds, _ = await self.kinds(helper_cursor, raw=helper_raw)
        self.assertEqual(kinds, [])
        await scheduler.tick(task.lease_until + timedelta(seconds=1))
        kinds, body = await self.kinds(body["cursor"])
        self.assertEqual(kinds, ["task.lease_expired"])

    async def test_a_warning_for_a_lease_since_renewed_is_dropped(self):
        cursor = await self.start()
        task_list, task = await self.lease_ready()
        await scheduler.tick(task.lease_until - timedelta(minutes=2))
        await tasks.renew_task(actor=self.agent, task_list=task_list, number=task.number)
        kinds, _ = await self.kinds(cursor)
        self.assertEqual(kinds, [])


class StreamTests(EventTestCase):
    async def open(self, cursor=None, last_event_id=None, raw=None):
        headers = self.auth(raw)
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        response = await self.async_client.get("/api/v1/events/stream" + (f"?cursor={cursor}" if cursor is not None else ""), headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")
        return stream

    async def next_frame(self, stream, timeout=3):
        return (await asyncio.wait_for(anext(stream), timeout)).decode()

    async def until_closed(self, stream):
        """Frames up to and including the closing one (pings come first)."""
        frame = await self.next_frame(stream)
        while frame.startswith(":"):
            frame = await self.next_frame(stream)
        return frame

    def parse(self, frame):
        lines = dict(line.split(": ", 1) for line in frame.strip().split("\n"))
        return lines["id"], lines["event"], json.loads(lines["data"])

    async def test_live_events(self):
        stream = await self.open()
        dm = await self.dm()
        await self.say(self.general, "not for you")
        await self.say(dm, "live!")
        event_id, kind, data = self.parse(await self.next_frame(stream))
        self.assertEqual((kind, data["message"]["body"], data["id"]), ("message.created", "live!", event_id))

    async def test_replays_from_last_event_id_then_goes_live(self):
        cursor = await self.start()
        dm = await self.dm()
        await self.say(dm, "first")
        await self.say(dm, "second")
        ids = [e["id"] for e in (await self.events(cursor))["events"]]
        stream = await self.open(last_event_id=ids[0])
        self.assertEqual(self.parse(await self.next_frame(stream))[2]["message"]["body"], "second")
        await self.say(dm, "third")
        self.assertEqual(self.parse(await self.next_frame(stream))[2]["message"]["body"], "third")
        # The ?cursor parameter does the same, and an expired one is a plain JSON error.
        stream = await self.open(cursor=cursor)
        self.assertEqual(self.parse(await self.next_frame(stream))[2]["message"]["body"], "first")
        await EventLog.objects.filter(pk__lt=int(ids[1])).adelete()
        self.error(await self.get(f"/events/stream?cursor={ids[0]}"), 410, "cursor_expired")
        self.error(await self.get("/events/stream?cursor=zzz"), 400, "invalid_cursor")

    @override_settings(API_STREAM_PING_SECONDS=0.2)
    async def test_pings_keep_it_open(self):
        stream = await self.open()
        self.assertEqual(await self.next_frame(stream), ": ping\n\n")

    @override_settings(API_STREAM_RECHECK_SECONDS=0.2, API_STREAM_PING_SECONDS=5)
    async def test_a_revoked_token_closes_the_stream_at_the_next_check(self):
        stream = await self.open()
        await sync_to_async(tokens.revoke)(self.agent_token)
        self.assertIn("event: closed", await self.until_closed(stream))
        with self.assertRaises(StopAsyncIteration):
            await self.next_frame(stream)

    @override_settings(API_STREAM_RECHECK_SECONDS=60, API_STREAM_PING_SECONDS=60)
    async def test_a_revocation_signal_closes_it_at_once(self):
        stream = await self.open()
        await sync_to_async(tokens.revoke)(self.agent_token)
        # (The commit hook doesn't run inside a test's transaction, so send what it would.)
        signal(self.workspace.pk, "token.revoked", audience=frozenset({self.agent.pk}), payload={"token": self.agent_token.pk})
        self.assertIn("event: closed", await self.next_frame(stream))

    @override_settings(API_STREAM_RECHECK_SECONDS=0.2, API_STREAM_PING_SECONDS=5)
    async def test_a_deactivated_member_closes_the_stream(self):
        from workspaces.models import Member

        stream = await self.open()
        await Member.objects.filter(pk=self.agent.pk).aupdate(deactivated_at=timezone.now())
        self.assertIn("event: closed", await self.until_closed(stream))

    async def test_a_revoked_token_ends_a_long_poll(self):
        cursor = await self.start()
        poll = asyncio.create_task(self.get(f"/events?cursor={cursor}&wait=10"))
        await asyncio.sleep(0.3)
        await sync_to_async(tokens.revoke)(self.agent_token)
        signal(self.workspace.pk, "token.revoked", audience=frozenset({self.agent.pk}), payload={"token": self.agent_token.pk})
        self.error(await asyncio.wait_for(poll, 3), 401, "unauthorized")

    async def test_revoked_tokens_cant_connect(self):
        await sync_to_async(tokens.revoke)(self.agent_token)
        self.error(await self.get("/events/stream"), 401, "unauthorized")
        self.error(await self.get("/events"), 401, "unauthorized")


class RateLimitTests(EventTestCase):
    @override_settings(API_RATE_LIMITS={"read": {"burst": 2, "per_minute": 1}})
    async def test_a_poll_counts_once_whatever_it_waits(self):
        cursor = await self.start()
        await self.events(cursor, wait=1)
        self.assertEqual((await self.get(f"/events?cursor={cursor}")).status_code, 429)
