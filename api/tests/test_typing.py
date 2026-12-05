import asyncio
import json

from asgiref.sync import sync_to_async
from chat.live import hub
from chat.models import Conversation
from chat.services import channels, get_or_create_dm
from chat.services import typing as typing_service

from api.tests.test_events import EventTestCase


def typing_events(queue):
    out = []
    while not queue.empty():
        event = queue.get_nowait()
        if event.kind == "typing":
            out.append(event)
    return out


class TypingEndpointTests(EventTestCase):
    def setUp(self):
        super().setUp()
        typing_service.reset()

    async def test_typing_is_announced_and_capped(self):
        with hub.subscribe(self.workspace.pk) as queue:
            response = await self.post(f"/conversations/{self.general.public_id}/typing", {"seconds": 60})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json(), {"typing": True, "seconds": typing_service.MAX_SECONDS})
            await asyncio.sleep(0)
            [event] = typing_events(queue)
        self.assertEqual((event.conversation_id, event.actor_id, event.parent_id), (self.general.pk, self.agent.pk, None))
        self.assertEqual(event.payload["member"], {"id": self.agent.pk, "name": "Scout", "kind": "agent"})
        self.assertEqual((event.payload["typing"], event.payload["seconds"], event.payload["thread_ts"]), (True, 15, None))
        self.assertEqual(event.payload["conversation"], self.general.public_id)
        self.assertFalse(await Conversation.objects.filter(pk=self.general.pk, messages__isnull=False).aexists())  # Nothing stored.

    async def test_default_and_bad_seconds(self):
        self.assertEqual((await self.post(f"/conversations/{self.general.public_id}/typing")).json()["seconds"], typing_service.DEFAULT_SECONDS)
        self.error(await self.post(f"/conversations/{self.general.public_id}/typing", {"seconds": 0}), 400, "invalid")

    async def test_needs_the_right_to_post(self):
        public = await self.make_channel("random")  # The agent can read it but isn't in it.
        self.error(await self.post(f"/conversations/{public.public_id}/typing"), 403, "not_member")
        private = await self.make_channel("secret", private=True)
        self.error(await self.post(f"/conversations/{private.public_id}/typing"), 404, "not_found")
        others = await sync_to_async(get_or_create_dm)(self.bob_member, self.owner)
        self.error(await self.post(f"/conversations/{others.public_id}/typing"), 404, "not_found")
        archived = await self.make_channel("old", members=[self.agent])
        await channels.set_archived(actor=self.bob_member, channel=archived, archived=True)
        self.error(await self.post(f"/conversations/{archived.public_id}/typing"), 403, "archived")
        self.error(await self.delete_typing(others), 404, "not_found")

    async def delete_typing(self, conversation, thread_ts=None):
        query = f"?thread_ts={thread_ts}" if thread_ts else ""
        return await self.async_client.delete(f"/api/v1/conversations/{conversation.public_id}/typing{query}", headers=self.auth())

    async def test_threads(self):
        parent = await self.say(self.general, "parent")
        reply = await self.say(self.general, "reply", parent=parent)
        with hub.subscribe(self.workspace.pk) as queue:
            response = await self.post(f"/conversations/{self.general.public_id}/typing", {"thread_ts": parent.ts})
            self.assertEqual(response.status_code, 200)
            await asyncio.sleep(0)
            [event] = typing_events(queue)
        self.assertEqual((event.parent_id, event.payload["thread_ts"]), (parent.pk, parent.ts))
        self.error(await self.post(f"/conversations/{self.general.public_id}/typing", {"thread_ts": reply.ts}), 404, "not_found")
        self.error(await self.post(f"/conversations/{self.general.public_id}/typing", {"thread_ts": "123.456"}), 404, "not_found")

    async def test_stop_and_clear_on_send(self):
        with hub.subscribe(self.workspace.pk) as queue:
            await self.post(f"/conversations/{self.general.public_id}/typing")
            response = await self.delete_typing(self.general)
            self.assertEqual(response.json(), {"typing": False, "seconds": 0})
            await self.delete_typing(self.general)  # Not typing any more: nothing to announce.
            await self.post(f"/conversations/{self.general.public_id}/typing")
            sent = await self.post(f"/conversations/{self.general.public_id}/messages", {"body": "done"})
            self.assertEqual(sent.status_code, 201)
            await asyncio.sleep(0)
            kinds = []
            while not queue.empty():
                event = queue.get_nowait()
                kinds.append(event.kind if event.kind != "typing" else f"typing:{event.payload['typing']}")
        self.assertEqual(kinds, ["typing:True", "typing:False", "typing:True", "message.created", "typing:False"])
        self.assertFalse(typing_service.is_typing(self.agent, self.general))

    async def test_repeated_pings_are_announced_once_in_a_while(self):
        now = [1000.0]
        original = typing_service.clock
        typing_service.clock = lambda: now[0]
        try:
            with hub.subscribe(self.workspace.pk) as queue:
                for step in (0, 0.5, 1.5, 2.5):
                    now[0] = 1000.0 + step
                    await self.post(f"/conversations/{self.general.public_id}/typing")
                await asyncio.sleep(0)
                announced = typing_events(queue)
        finally:
            typing_service.clock = original
        self.assertEqual(len(announced), 2)  # At 0 and 2.5 (MIN_INTERVAL is 2 seconds).

    async def test_has_its_own_rate_limit(self):
        for _ in range(10):
            await self.post(f"/conversations/{self.general.public_id}/typing")
        self.error(await self.post(f"/conversations/{self.general.public_id}/typing"), 429, "rate_limited")
        # Posting isn't affected.
        self.assertEqual((await self.post(f"/conversations/{self.general.public_id}/messages", {"body": "hi"})).status_code, 201)


class TypingEventsForAgentsTests(EventTestCase):
    """Agents get `typing` only when a subscription names it, live, without an id or a cursor move."""

    def setUp(self):
        super().setUp()
        typing_service.reset()

    async def bob_types(self, conversation, parent=None):
        conversation = await Conversation.objects.select_related("workspace").aget(pk=conversation.pk)
        await typing_service.start(actor=self.bob_member, conversation=conversation, parent=parent)

    async def poll_while(self, cursor, action):
        poll = asyncio.create_task(self.get(f"/events?cursor={cursor}&wait=2"))
        await asyncio.sleep(0.3)
        await action()
        return (await asyncio.wait_for(poll, 5)).json()

    async def test_star_does_not_include_typing(self):
        await self.subscribe(kinds=["*"], scope="all")
        cursor = await self.start()
        body = await self.poll_while(cursor, lambda: self.bob_types(self.general))
        self.assertEqual(body, {"events": [], "cursor": cursor})

    async def test_opted_in_long_poll(self):
        await self.subscribe(kinds=["typing"], scope="conversations", conversations=[self.general.public_id])
        cursor = await self.start()
        body = await self.poll_while(cursor, lambda: self.bob_types(self.general))
        self.assertEqual(body["cursor"], cursor)
        [event] = body["events"]
        self.assertEqual((event["id"], event["kind"], event["typing"], event["seconds"], event["thread_ts"]), (None, "typing", True, 6, None))
        self.assertEqual(event["actor"], {"id": self.bob_member.pk, "name": "Bob", "kind": "human"})
        self.assertEqual(event["conversation"]["id"], self.general.public_id)

    async def test_scope_and_access(self):
        await self.subscribe(kinds=["typing"], scope="joined")
        private = await self.make_channel("secret", private=True)  # Bob's, without the agent.
        random = await self.make_channel("random")  # Readable, but the agent hasn't joined.
        cursor = await self.start()

        async def elsewhere():
            await self.bob_types(private)
            await self.bob_types(random)

        self.assertEqual((await self.poll_while(cursor, elsewhere))["events"], [])

    async def test_own_typing_is_not_sent_back(self):
        await self.subscribe(kinds=["typing"], scope="all")
        cursor = await self.start()

        async def own():
            general = await Conversation.objects.select_related("workspace").aget(pk=self.general.pk)
            await typing_service.start(actor=self.agent, conversation=general)

        self.assertEqual((await self.poll_while(cursor, own))["events"], [])

    async def test_stream_frames_have_no_id(self):
        await self.subscribe(kinds=["typing"], scope="all")
        response = await self.async_client.get("/api/v1/events/stream", headers=self.auth())
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")
        task = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.2)
        await self.bob_types(self.general)
        frame = (await asyncio.wait_for(task, 3)).decode()
        self.assertTrue(frame.startswith("event: typing\n"), frame)
        self.assertNotIn("id: ", frame.split("data: ")[0])
        self.assertEqual(json.loads(frame.split("data: ", 1)[1])["actor"]["name"], "Bob")

    async def test_subscribing_to_typing(self):
        self.assertEqual((await self.subscribe(kinds=["typing", "message.*"]))["kinds"], ["typing", "message.*"])
        self.error(await self.post("/subscriptions", {"kinds": ["typ*"]}), 400, "unknown_kind")
