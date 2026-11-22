from urllib.parse import unquote

from asgiref.sync import sync_to_async
from chat.models import GENERAL_CHANNEL, Conversation, Embed, LinkPreview, Message, Reaction
from chat.services import channels, get_or_create_dm, messages
from django.db import connection
from django.test.utils import CaptureQueriesContext

from api.messages_out import serialize_message, serialize_messages
from api.tests.test_conversations import ConversationTestCase


class MessageTestCase(ConversationTestCase):
    def setUp(self):
        super().setUp()
        # A real ASGI server gives views the percent-decoded path as Unicode; the test client
        # would hand over its UTF-8 bytes read as Latin-1, which breaks emoji in URLs.
        self.async_client._get_path = lambda parsed: unquote(parsed.path)

    async def setUp_channel(self, name="random", **kwargs):
        channel = await self.make_channel(name, members=[self.agent], **kwargs)
        return channel, f"/conversations/{channel.public_id}/messages"

    async def fetch(self, message):
        """The message as the model layer holds it, for serializing directly."""
        return await Message.objects.select_related("author", "parent", "conversation__workspace").aget(pk=message.pk)


class SendTests(MessageTestCase):
    async def test_send_and_get(self):
        channel, url = await self.setUp_channel()
        response = await self.post(url, {"body": f"Hello <@{self.bob_member.pk}>, see <#{self.general.public_id}>"})
        self.assertEqual(response.status_code, 201, response.content)
        message = response.json()
        self.assertEqual(message["conversation"], channel.public_id)
        self.assertEqual(message["author"], {"id": self.agent.pk, "name": "Scout", "kind": "agent"})
        self.assertEqual(message["mentions"], {str(self.bob_member.pk): "Bob"})
        self.assertEqual(message["channels"], {self.general.public_id: "general"})
        self.assertEqual((message["thread_ts"], message["reply_count"], message["latest_reply"]), (None, 0, None))
        self.assertEqual((message["reactions"], message["files"], message["embeds"], message["links"]), ([], [], [], []))
        self.assertEqual((message["deleted"], message["edited_at"]), (False, None))
        stamp = message["ts"].replace(".", "")
        self.assertEqual(message["permalink"], f"http://testserver/w/acme/{channel.public_id}/p{stamp}/")
        again = (await self.get(f"{url}/{message['ts']}")).json()
        self.assertEqual(again, message)

    async def test_validation(self):
        channel, url = await self.setUp_channel()
        self.error(await self.post(url, {"body": "  "}), 400, "empty")
        self.error(await self.post(url, {"body": "x" * 8001}), 400, "too_long")
        self.error(await self.post(url, {"body": "x", "client_msg_id": "c" * 65}), 400, "invalid")
        self.error(await self.post(url, {"body": "x", "files": [999]}), 400, "bad_upload")
        self.error(await self.post(url, {}), 400, "empty")
        self.error(await self.post(url, {"body": "x", "thread_ts": "1.000000"}), 404, "not_found")

    async def test_cannot_post_unless_member_or_archived(self):
        public = await self.make_channel("elsewhere")
        self.error(await self.post(f"/conversations/{public.public_id}/messages", {"body": "hi"}), 403, "not_member")
        channel, url = await self.setUp_channel()
        await channels.set_archived(actor=self.bob_member, channel=channel, archived=True)
        self.error(await self.post(url, {"body": "hi"}), 403, "archived")

    async def test_thread_replies(self):
        channel, url = await self.setUp_channel()
        parent = (await self.post(url, {"body": "question"})).json()
        reply = (await self.post(url, {"body": "answer", "thread_ts": parent["ts"]})).json()
        self.assertEqual(reply["thread_ts"], parent["ts"])
        self.assertEqual(reply["reply_count"], 0)
        self.error(await self.post(url, {"body": "deeper", "thread_ts": reply["ts"]}), 400, "thread_depth")
        parent = (await self.get(f"{url}/{parent['ts']}")).json()
        self.assertEqual(parent["reply_count"], 1)
        self.assertIsNotNone(parent["latest_reply"])
        # Replies stay out of the history; the thread has them.
        history = (await self.get(url)).json()["items"]
        self.assertEqual([m["ts"] for m in history], [parent["ts"]])
        self.assertEqual(history[0]["reply_count"], 1)
        replies = (await self.get(f"{url}/{parent['ts']}/replies")).json()
        self.assertEqual([m["ts"] for m in replies["items"]], [reply["ts"]])
        self.assertIsNone(replies["next_cursor"])
        self.error(await self.get(f"{url}/{reply['ts']}/replies"), 404, "not_found")

    async def test_replies_are_paginated_oldest_first(self):
        channel, url = await self.setUp_channel()
        parent = (await self.post(url, {"body": "p"})).json()
        sent = [(await self.post(url, {"body": f"r{n}", "thread_ts": parent["ts"]})).json()["ts"] for n in range(5)]
        first = (await self.get(f"{url}/{parent['ts']}/replies?limit=2")).json()
        second = (await self.get(f"{url}/{parent['ts']}/replies?limit=10&cursor={first['next_cursor']}")).json()
        self.assertEqual([m["ts"] for m in first["items"] + second["items"]], sent)
        self.assertIsNone(second["next_cursor"])

    async def test_client_msg_id_makes_retries_safe(self):
        channel, url = await self.setUp_channel()
        first = await self.post(url, {"body": "once", "client_msg_id": "abc"})
        second = await self.post(url, {"body": "once", "client_msg_id": "abc"})
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.json()["ts"], second.json()["ts"])
        self.assertEqual(await Message.objects.filter(conversation=channel, body="once").acount(), 1)
        other = (await self.post(url, {"body": "twice", "client_msg_id": "def"})).json()
        self.assertNotEqual(other["ts"], first.json()["ts"])
        # The id is per author and conversation.
        bob = await messages.send_message(actor=self.bob_member, conversation=await Conversation.objects.select_related("workspace").aget(pk=channel.pk), body="bob's", client_msg_id="abc")
        self.assertNotEqual(bob.ts, first.json()["ts"])


class HistoryTests(MessageTestCase):
    async def seed(self, count=7):
        channel, url = await self.setUp_channel()
        sent = [(await self.post(url, {"body": f"m{n}"})).json()["ts"] for n in range(count)]
        return url, sent

    async def ts(self, url, query=""):
        body = (await self.get(f"{url}{query}")).json()
        return [m["ts"] for m in body["items"]], body

    async def test_newest_page_then_before(self):
        url, sent = await self.seed()
        got, body = await self.ts(url, "?limit=3")
        self.assertEqual(got, sent[-3:])
        self.assertEqual((body["has_more_before"], body["has_more_after"]), (True, False))
        got, body = await self.ts(url, f"?limit=3&before={got[0]}")
        self.assertEqual(got, sent[1:4])
        got, body = await self.ts(url, f"?limit=3&before={got[0]}")
        self.assertEqual(got, sent[:1])
        self.assertEqual((body["has_more_before"], body["has_more_after"]), (False, True))
        got, body = await self.ts(url)
        self.assertEqual((got, body["has_more_before"]), (sent, False))

    async def test_after(self):
        url, sent = await self.seed()
        got, body = await self.ts(url, f"?limit=3&after={sent[1]}")
        self.assertEqual((got, body["has_more_after"]), (sent[2:5], True))
        got, body = await self.ts(url, f"?limit=3&after={sent[3]}")
        self.assertEqual((got, body["has_more_after"]), (sent[4:], False))
        got, body = await self.ts(url, f"?after={sent[-1]}")
        self.assertEqual((got, body["has_more_after"]), ([], False))

    async def test_around(self):
        url, sent = await self.seed()
        got, body = await self.ts(url, f"?limit=5&around={sent[3]}")
        self.assertEqual(got, sent[1:6])
        self.assertEqual((body["has_more_before"], body["has_more_after"]), (True, True))
        got, body = await self.ts(url, f"?limit=5&around={sent[0]}")
        self.assertEqual((got, body["has_more_before"]), (sent[:3], False))

    async def test_bad_windows(self):
        url, sent = await self.seed(2)
        self.error(await self.get(f"{url}?before={sent[0]}&after={sent[1]}"), 400, "bad_window")
        self.error(await self.get(f"{url}?before=1.000000"), 404, "not_found")
        self.error(await self.get(f"{url}?limit=0"), 400, "invalid")
        self.error(await self.get(f"{url}?limit=201"), 400, "invalid")

    async def test_public_channels_are_readable_without_joining(self):
        public = await self.make_channel("announce")
        await self.say(public, "news")
        body = (await self.get(f"/conversations/{public.public_id}/messages")).json()
        self.assertEqual([m["body"] for m in body["items"]], ["news"])


class EditDeleteTests(MessageTestCase):
    async def test_edit(self):
        channel, url = await self.setUp_channel()
        sent = (await self.post(url, {"body": "typo"})).json()
        edited = (await self.patch(f"{url}/{sent['ts']}", {"body": "fixed"})).json()
        self.assertEqual((edited["body"], edited["ts"]), ("fixed", sent["ts"]))
        self.assertIsNotNone(edited["edited_at"])
        self.error(await self.patch(f"{url}/{sent['ts']}", {"body": ""}), 400, "empty")
        theirs = await self.say(channel, "bob's")
        self.error(await self.patch(f"{url}/{theirs.ts}", {"body": "mine now"}), 403, "cannot_edit")
        await channels.set_archived(actor=self.bob_member, channel=channel, archived=True)
        self.error(await self.patch(f"{url}/{sent['ts']}", {"body": "again"}), 403, "cannot_edit")

    async def test_delete_and_placeholder(self):
        channel, url = await self.setUp_channel()
        plain = (await self.post(url, {"body": "plain"})).json()
        body = (await self.send("delete", f"{url}/{plain['ts']}")).json()
        self.assertEqual(body, {"ts": plain["ts"], "deleted": True, "left_placeholder": False})
        self.error(await self.get(f"{url}/{plain['ts']}"), 404, "not_found")
        threaded = (await self.post(url, {"body": "threaded"})).json()
        await self.post(url, {"body": "reply", "thread_ts": threaded["ts"]})
        self.assertTrue((await self.send("delete", f"{url}/{threaded['ts']}")).json()["left_placeholder"])
        placeholder = (await self.get(f"{url}/{threaded['ts']}")).json()
        self.assertEqual((placeholder["deleted"], placeholder["body"], placeholder["reply_count"]), (True, "", 1))
        theirs = await self.say(channel, "bob's")
        self.error(await self.send("delete", f"{url}/{theirs.ts}"), 403, "cannot_delete")

    async def test_remove_embed(self):
        channel, url = await self.setUp_channel()
        sent = (await self.post(url, {"body": "look"})).json()
        message = await Message.objects.aget(conversation=channel, ts=sent["ts"])
        preview = await LinkPreview.objects.acreate(url_hash="a" * 64, url="https://example.com/", status="ready", title="Example", description="d", site_name="example.com")
        embed = await Embed.objects.acreate(message=message, preview=preview, url="https://example.com/")
        shown = (await self.get(f"{url}/{sent['ts']}")).json()
        self.assertEqual([(e["id"], e["title"], e["site_name"], e["kind"], e["image"]) for e in shown["embeds"]], [(embed.pk, "Example", "example.com", "page", None)])
        gone = (await self.send("delete", f"{url}/{sent['ts']}/embeds/{embed.pk}")).json()
        self.assertEqual(gone["embeds"], [])
        self.error(await self.send("delete", f"{url}/{sent['ts']}/embeds/{embed.pk + 99}"), 404, "not_found")

    async def test_remove_embed_only_by_author(self):
        channel, url = await self.setUp_channel()
        theirs = await self.say(channel, "bob's")
        preview = await LinkPreview.objects.acreate(url_hash="b" * 64, url="https://example.com/", status="ready")
        embed = await Embed.objects.acreate(message=theirs, preview=preview, url="https://example.com/")
        self.error(await self.send("delete", f"{url}/{theirs.ts}/embeds/{embed.pk}"), 403, "cannot_edit")


class PrivacyTests(MessageTestCase):
    async def test_outsider_gets_404_everywhere(self):
        private = await self.make_channel("secret", private=True, members=[self.owner])
        sent = await self.say(private, "classified")
        base = f"/conversations/{private.public_id}/messages"
        for path in (base, f"{base}/{sent.ts}", f"{base}/{sent.ts}/replies", f"{base}/{sent.ts}/reactions"):
            self.error(await self.get(path), 404, "not_found")
        self.error(await self.post(base, {"body": "hi"}), 404, "not_found")
        self.error(await self.patch(f"{base}/{sent.ts}", {"body": "hi"}), 404, "not_found")
        self.error(await self.send("delete", f"{base}/{sent.ts}"), 404, "not_found")
        self.error(await self.put(f"{base}/{sent.ts}/reactions/%F0%9F%91%8D", None), 404, "not_found")

    async def test_other_workspace_conversation_is_404(self):
        elsewhere = await Conversation.objects.aget(workspace=self.other_workspace, name=GENERAL_CHANNEL)
        self.error(await self.get(f"/conversations/{elsewhere.public_id}/messages"), 404, "not_found")
        self.error(await self.post(f"/conversations/{elsewhere.public_id}/messages", {"body": "hi"}), 404, "not_found")

    async def test_private_channel_names_only_for_those_who_see_them(self):
        private = await self.make_channel("secret-plans", private=True, members=[self.owner])
        public = await self.make_channel("random", members=[self.agent])
        body = f"see <#{private.public_id}> and #secret-plans and <#{public.public_id}>"
        sent = await self.say(public, body)
        message = await self.fetch(sent)
        for viewer, expected in (
            (self.agent, {public.public_id: "random"}),
            (self.owner, {public.public_id: "random", private.public_id: "secret-plans"}),  # A member of it.
            (self.carol_member, {public.public_id: "random", private.public_id: "secret-plans"}),  # An admin.
            (self.bob_member, {public.public_id: "random", private.public_id: "secret-plans"}),  # Created it.
        ):
            out = await serialize_message(message, viewer, "http://x")
            self.assertEqual(out["channels"], expected, viewer.display_name)
        stranger = (await self.fetch(sent))
        agent_view = await serialize_message(stranger, self.agent)
        self.assertNotIn("secret", str(agent_view["channels"]))

    async def test_links_to_private_things_hide_their_titles(self):
        private = await self.make_channel("secret-plans", private=True, members=[self.owner])
        secret_message = await self.say(private, "the plan is X")
        public = await self.make_channel("random", members=[self.agent])
        links = [
            f"/w/acme/{private.public_id}/",
            f"/w/acme/{private.public_id}/p{secret_message.ts.replace('.', '')}/",
            f"/w/acme/{public.public_id}/",
        ]
        sent = await self.say(public, "links: " + " ".join(f"<http://testserver{link}>" for link in links))
        message = await self.fetch(sent)
        agent_view = await serialize_message(message, self.agent, "http://testserver")
        by_kind = [(link["kind"], link["id"], link["title"]) for link in agent_view["links"]]
        self.assertEqual(
            by_kind, [("conversation", private.public_id, None), ("message", secret_message.ts, None), ("conversation", public.public_id, "random")]
        )
        self.assertTrue(agent_view["links"][0]["url"].startswith("http://testserver/w/acme/"))
        self.assertNotIn("the plan is X", str(agent_view))
        member_view = await serialize_message(await self.fetch(sent), self.owner, "http://testserver")
        self.assertEqual([link["title"] for link in member_view["links"]], ["secret-plans", "the plan is X", "random"])


class SerializerTests(MessageTestCase):
    async def count_queries(self, awaitable) -> dict:
        """Run an awaitable and return its result and the queries it made (the capture context is sync, so enter it in the DB thread)."""
        context = CaptureQueriesContext(connection)
        await sync_to_async(context.__enter__)()
        try:
            result = await awaitable
        finally:
            await sync_to_async(context.__exit__)(None, None, None)
        return {"result": result, "queries": list(context.captured_queries)}

    async def test_query_count_does_not_grow_with_messages(self):
        channel, url = await self.setUp_channel()
        other = await self.make_channel("elsewhere")

        async def build(n):
            made = []
            for i in range(n):
                m = await self.say(channel, f"hi <@{self.agent.pk}> <#{other.public_id}> {i}", actor=self.bob_member)
                await Reaction.objects.acreate(message=m, member=self.agent, emoji="👍")
                parent = await self.fetch(m)
                if i % 2:
                    await self.say(channel, "reply", parent=parent)
                made.append(m)
            return made

        small = await build(2)
        small = [await self.fetch(m) for m in small]
        large = await build(12)
        large = [await self.fetch(m) for m in large]
        few = await self.count_queries(serialize_messages(small, self.agent, "http://x"))
        many = await self.count_queries(serialize_messages(large, self.agent, "http://x"))
        out = many.pop("result")
        few, many = few["queries"], many["queries"]
        self.assertEqual(len(few), len(many), [q["sql"][:80] for q in many])
        self.assertLess(len(many), 25)
        self.assertEqual(len(out), 12)
        self.assertEqual({tuple(m["reactions"][0]["members"]) for m in out}, {(self.agent.pk,)})
        self.assertEqual([m["reply_count"] for m in out][:2], [0, 1])

    async def test_works_on_messages_with_nothing_preloaded(self):
        channel, url = await self.setUp_channel()
        parent = await self.say(channel, "p")
        reply = await self.say(channel, "r", parent=await self.fetch(parent))
        bare = [m async for m in Message.objects.filter(pk__in=[parent.pk, reply.pk]).order_by("pk")]
        for m in bare:
            m.conversation = channel
        out = await serialize_messages(bare, self.agent)
        self.assertEqual([m["thread_ts"] for m in out], [None, parent.ts])
        self.assertEqual(out[0]["permalink"].split("/w/")[0], "")  # No base URL: a path.
        self.assertEqual(await serialize_messages([], self.agent), [])

    async def test_dm_message(self):
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        sent = (await self.post(f"/conversations/{dm.public_id}/messages", {"body": "psst"})).json()
        self.assertEqual(sent["conversation"], dm.public_id)
        self.assertEqual((await self.get(f"/conversations/{dm.public_id}/messages")).json()["items"][0]["body"], "psst")
