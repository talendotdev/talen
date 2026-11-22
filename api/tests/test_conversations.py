from asgiref.sync import sync_to_async
from chat.models import GENERAL_CHANNEL, Activity, Conversation, ConversationMember, Message
from chat.services import channels, get_or_create_dm, messages

from api.tests.base import ApiTestCase


class ConversationTestCase(ApiTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.general = Conversation.objects.get(workspace=cls.workspace, name=GENERAL_CHANNEL)

    async def make_channel(self, name, creator=None, private=False, members=()):
        creator = creator or self.bob_member
        channel = await channels.new_channel(actor=creator, name=name, is_private=private, member_ids=[m.pk for m in members])
        return channel

    async def say(self, conversation, body="hi", actor=None, **kwargs):
        conversation = await Conversation.objects.select_related("workspace").aget(pk=conversation.pk)
        return await messages.send_message(actor=actor or self.bob_member, conversation=conversation, body=body, **kwargs)


class ListConversationsTests(ConversationTestCase):
    async def test_lists_visible_conversations_with_state(self):
        public = await self.make_channel("random")
        private = await self.make_channel("secret", private=True, members=[self.owner])
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        await sync_to_async(get_or_create_dm)(self.bob_member, self.owner)  # Someone else's DM.
        body = (await self.get("/conversations")).json()
        ids = {c["id"]: c for c in body["items"]}
        self.assertEqual(set(ids), {self.general.public_id, public.public_id, dm.public_id})
        self.assertNotIn(private.public_id, ids)
        self.assertIsNone(body["next_cursor"])
        general = ids[self.general.public_id]
        self.assertEqual((general["kind"], general["name"], general["is_member"], general["is_private"]), ("channel", "general", True, False))
        self.assertEqual(general["member_count"], 2)  # The owner and the agent.
        self.assertEqual(general["notify"], "mentions")
        random = ids[public.public_id]
        self.assertEqual((random["is_member"], random["notify"], random["unread"], random["member_count"]), (False, None, False, 1))
        direct = ids[dm.public_id]
        self.assertEqual((direct["kind"], direct["name"]), ("dm", None))
        self.assertEqual((direct["partner"]["id"], direct["partner"]["name"]), (self.bob_member.pk, "Bob"))

    async def test_filters(self):
        public = await self.make_channel("random")
        await channels.join_channel(actor=self.agent, channel=public)
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        other = await self.make_channel("elsewhere")
        archived = await self.make_channel("old")
        await channels.set_archived(actor=self.bob_member, channel=archived, archived=True)

        async def ids(query):
            return {c["id"] for c in (await self.get(f"/conversations{query}")).json()["items"]}

        everything = {self.general.public_id, public.public_id, dm.public_id, other.public_id}
        self.assertEqual(await ids(""), everything)
        self.assertEqual(await ids("?kind=dm"), {dm.public_id})
        self.assertEqual(await ids("?kind=channel&joined=true"), {self.general.public_id, public.public_id})
        self.assertEqual(await ids("?archived=true"), {archived.public_id})
        self.error(await self.get("/conversations?kind=group"), 400, "invalid")

    async def test_pagination(self):
        for n in range(5):
            await self.make_channel(f"ch-{n}")
        first = (await self.get("/conversations?limit=3")).json()
        self.assertEqual(len(first["items"]), 3)
        second = (await self.get(f"/conversations?limit=3&cursor={first['next_cursor']}")).json()
        self.assertEqual(len(second["items"]), 3)
        self.assertIsNone(second["next_cursor"])
        all_ids = [c["id"] for c in first["items"] + second["items"]]
        self.assertEqual(len(set(all_ids)), 6)

    async def test_unread_and_mentions(self):
        channel = await self.make_channel("random", members=[self.agent])
        await self.say(channel, "first")
        await self.say(channel, f"<@{self.agent.pk}> look")
        state = (await self.get(f"/conversations/{channel.public_id}")).json()
        self.assertTrue(state["unread"])
        self.assertEqual(state["mention_count"], 1)
        self.assertIsNone(state["last_read_at"])
        # Replies don't make a conversation unread; our own messages never do.
        read = (await self.post(f"/conversations/{channel.public_id}/read")).json()
        self.assertEqual((read["unread"], read["mention_count"]), (False, 0))
        self.assertIsNotNone(read["last_read_at"])

    async def test_get_hides_private_conversations(self):
        private = await self.make_channel("secret", private=True, members=[self.owner])
        dm = await sync_to_async(get_or_create_dm)(self.bob_member, self.owner)
        for conversation in (private, dm):
            self.error(await self.get(f"/conversations/{conversation.public_id}"), 404, "not_found")
        self.error(await self.get("/conversations/CNOSUCHONE0"), 404, "not_found")
        # Another workspace's conversation doesn't exist for us.
        elsewhere = await Conversation.objects.aget(workspace=self.other_workspace, name=GENERAL_CHANNEL)
        self.error(await self.get(f"/conversations/{elsewhere.public_id}"), 404, "not_found")

    async def test_members_of_a_private_channel_see_it(self):
        private = await self.make_channel("secret", private=True, members=[self.agent])
        body = (await self.get(f"/conversations/{private.public_id}")).json()
        self.assertEqual((body["is_private"], body["is_member"], body["member_count"]), (True, True, 2))
        self.assertIn(private.public_id, [c["id"] for c in (await self.get("/conversations")).json()["items"]])


class MembershipTests(ConversationTestCase):
    async def test_join_and_leave_are_idempotent(self):
        channel = await self.make_channel("random")
        for _ in range(2):
            body = (await self.post(f"/conversations/{channel.public_id}/join")).json()
            self.assertTrue(body["is_member"])
        self.assertEqual(await ConversationMember.objects.filter(conversation=channel, member=self.agent).acount(), 1)
        for _ in range(2):
            body = (await self.post(f"/conversations/{channel.public_id}/leave")).json()
            self.assertFalse(body["is_member"])

    async def test_cannot_join_private_or_dm_or_archived(self):
        private = await self.make_channel("secret", private=True)
        self.error(await self.post(f"/conversations/{private.public_id}/join"), 404, "not_found")
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        self.error(await self.post(f"/conversations/{dm.public_id}/join"), 400, "not_a_channel")
        archived = await self.make_channel("old")
        await channels.set_archived(actor=self.bob_member, channel=archived, archived=True)
        self.error(await self.post(f"/conversations/{archived.public_id}/join"), 403, "archived")

    async def test_general_cannot_be_left(self):
        self.error(await self.post(f"/conversations/{self.general.public_id}/leave"), 403, "cannot_leave")

    async def test_notify(self):
        channel = await self.make_channel("random", members=[self.agent])
        body = (await self.patch(f"/conversations/{channel.public_id}/notify", {"level": "mute"})).json()
        self.assertEqual(body["notify"], "mute")
        self.error(await self.patch(f"/conversations/{channel.public_id}/notify", {"level": "loud"}), 400, "invalid")
        public = await self.make_channel("other")
        self.error(await self.patch(f"/conversations/{public.public_id}/notify", {"level": "all"}), 403, "not_member")

    async def test_members_list_add_remove(self):
        channel = await self.make_channel("team", creator=self.bob_member, members=[self.agent])
        body = (await self.get(f"/conversations/{channel.public_id}/members")).json()
        self.assertEqual({m["id"] for m in body["items"]}, {self.bob_member.pk, self.agent.pk})
        added = (await self.post(f"/conversations/{channel.public_id}/members", {"members": [self.owner.pk, self.agent.pk]})).json()
        self.assertEqual([m["id"] for m in added["added"]], [self.owner.pk])
        self.error(await self.post(f"/conversations/{channel.public_id}/members", {"members": [self.other_owner.pk]}), 400, "unknown_member")
        self.error(await self.post(f"/conversations/{channel.public_id}/members", {"members": []}), 400, "invalid")
        # Only its creator and admins remove people.
        self.error(await self.send("delete", f"/conversations/{channel.public_id}/members/{self.owner.pk}"), 403, "cannot_remove")
        # An agent that creates a channel manages it.
        own, maker_token = await sync_to_async(self.new_agent)("Maker")
        created = (await self.post("/channels", {"name": "makers", "members": [self.owner.pk]}, raw=maker_token)).json()
        response = await self.send("delete", f"/conversations/{created['id']}/members/{self.owner.pk}", raw=maker_token)
        self.assertEqual(response.status_code, 204)
        again = await self.send("delete", f"/conversations/{created['id']}/members/{self.owner.pk}", raw=maker_token)
        self.assertEqual(again.status_code, 204)
        self.error(await self.send("delete", f"/conversations/{created['id']}/members/{own.pk}", raw=maker_token), 400, "use_leave")

    async def test_members_of_private_and_dm_hidden(self):
        private = await self.make_channel("secret", private=True, members=[self.owner])
        self.error(await self.get(f"/conversations/{private.public_id}/members"), 404, "not_found")
        self.error(await self.post(f"/conversations/{private.public_id}/members", {"members": [self.agent.pk]}), 404, "not_found")
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        self.error(await self.post(f"/conversations/{dm.public_id}/members", {"members": [self.owner.pk]}), 404, "not_found")
        self.assertEqual((await self.get(f"/conversations/{dm.public_id}/members")).status_code, 200)

    async def test_read_up_to_a_ts_and_threads(self):
        channel = await self.make_channel("random", members=[self.agent])
        first = await self.say(channel, f"<@{self.agent.pk}> one")
        second = await self.say(channel, f"<@{self.agent.pk}> two")
        body = (await self.post(f"/conversations/{channel.public_id}/read", {"ts": first.ts})).json()
        self.assertTrue(body["unread"])
        self.assertEqual(body["mention_count"], 1)
        # The marker never moves backwards.
        await self.post(f"/conversations/{channel.public_id}/read", {"ts": second.ts})
        body = (await self.post(f"/conversations/{channel.public_id}/read", {"ts": first.ts})).json()
        self.assertEqual((body["unread"], body["mention_count"]), (False, 0))
        reply = await self.say(channel, f"<@{self.agent.pk}> in thread", parent=await Message.objects.select_related("author", "parent").aget(pk=first.pk))
        self.assertTrue(await Activity.objects.filter(recipient=self.agent, message=reply, read_at=None).aexists())
        await self.post(f"/conversations/{channel.public_id}/read", {"thread_ts": first.ts})
        self.assertFalse(await Activity.objects.filter(recipient=self.agent, message=reply, read_at=None).aexists())
        self.error(await self.post(f"/conversations/{channel.public_id}/read", {"ts": "1.000000"}), 404, "not_found")
        self.error(await self.post(f"/conversations/{channel.public_id}/read", {"ts": reply.ts}), 404, "not_found")


class ChannelTests(ConversationTestCase):
    async def test_create_edit_privacy_archive_delete(self):
        response = await self.post("/channels", {"name": "Launch Plans", "topic": "t", "description": "d", "is_private": True, "members": [self.owner.pk]})
        self.assertEqual(response.status_code, 201, response.content)
        channel = response.json()
        self.assertEqual((channel["name"], channel["topic"], channel["is_private"], channel["member_count"], channel["is_member"]), ("launch-plans", "t", True, 2, True))
        self.assertEqual(channel["created_by"], self.agent.pk)
        cid = channel["id"]
        edited = (await self.patch(f"/channels/{cid}", {"topic": "new topic", "name": "launch"})).json()
        self.assertEqual((edited["name"], edited["topic"], edited["description"]), ("launch", "new topic", "d"))
        public = (await self.post(f"/channels/{cid}/privacy", {"private": False})).json()
        self.assertFalse(public["is_private"])
        archived = (await self.post(f"/channels/{cid}/archive")).json()
        self.assertTrue(archived["archived"])
        self.assertTrue((await self.post(f"/channels/{cid}/archive")).json()["archived"])
        self.assertFalse((await self.post(f"/channels/{cid}/unarchive")).json()["archived"])
        response = await self.send("delete", f"/channels/{cid}")
        self.assertEqual(response.status_code, 204)
        self.error(await self.get(f"/conversations/{cid}"), 404, "not_found")

    async def test_validation_and_conflicts(self):
        self.error(await self.post("/channels", {"name": "!!!"}), 400, "bad_name")
        self.error(await self.post("/channels", {"name": "general"}), 409, "name_taken")
        self.error(await self.post("/channels", {"name": "x", "members": [self.other_owner.pk]}), 400, "unknown_member")
        self.error(await self.post("/channels", {"name": "x", "topic": "t" * 300}), 400, "too_long")
        self.error(await self.post("/channels", {}), 400, "invalid")
        await self.post("/channels", {"name": "one"})
        two = (await self.post("/channels", {"name": "two"})).json()
        self.error(await self.patch(f"/channels/{two['id']}", {"name": "one"}), 409, "name_taken")

    async def test_permissions(self):
        theirs = await self.make_channel("bobs")
        await channels.join_channel(actor=self.agent, channel=theirs)
        cid = theirs.public_id
        self.error(await self.patch(f"/channels/{cid}", {"topic": "x"}), 403, "cannot_edit")
        self.error(await self.post(f"/channels/{cid}/privacy", {"private": True}), 403, "cannot_edit")
        self.error(await self.post(f"/channels/{cid}/archive"), 403, "cannot_archive")
        self.error(await self.send("delete", f"/channels/{cid}"), 403, "cannot_delete")
        self.error(await self.patch(f"/channels/{self.general.public_id}", {"name": "main"}), 403, "cannot_edit")
        self.error(await self.send("delete", f"/channels/{self.general.public_id}"), 403, "cannot_delete")

    async def test_channel_routes_hide_dms_and_private_channels(self):
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        self.error(await self.patch(f"/channels/{dm.public_id}", {"topic": "x"}), 404, "not_found")
        private = await self.make_channel("secret", private=True)
        self.error(await self.send("delete", f"/channels/{private.public_id}"), 404, "not_found")
        self.error(await self.post(f"/channels/{private.public_id}/archive"), 404, "not_found")

    async def test_cannot_go_private_without_being_in_it(self):
        channel = await self.make_channel("bobs")
        self.error(await self.post(f"/channels/{channel.public_id}/privacy", {"private": True}), 403, "cannot_edit")


class DmTests(ConversationTestCase):
    async def test_open_dm_is_get_or_create(self):
        first = await self.post("/dms", {"member": self.bob_member.pk})
        self.assertEqual(first.status_code, 200, first.content)
        dm = first.json()
        self.assertEqual((dm["kind"], dm["partner"]["id"], dm["is_member"], dm["member_count"]), ("dm", self.bob_member.pk, True, 2))
        self.assertEqual((await self.post("/dms", {"member": self.bob_member.pk})).json()["id"], dm["id"])
        self.assertEqual(await Conversation.objects.filter(kind="dm").acount(), 1)
        notes = (await self.post("/dms", {"member": self.agent.pk})).json()
        self.assertEqual(notes["partner"]["id"], self.agent.pk)

    async def test_unknown_members(self):
        self.error(await self.post("/dms", {"member": 999999}), 400, "unknown_member")
        self.error(await self.post("/dms", {"member": self.other_owner.pk}), 400, "unknown_member")

    async def test_dm_is_private_to_its_two_members(self):
        dm = (await self.post("/dms", {"member": self.bob_member.pk})).json()
        stranger, token = await sync_to_async(self.new_agent)("Stranger")
        self.error(await self.get(f"/conversations/{dm['id']}", raw=token), 404, "not_found")
        self.error(await self.get(f"/conversations/{dm['id']}/messages", raw=token), 404, "not_found")
        listed = (await self.get("/conversations", raw=token)).json()["items"]
        self.assertNotIn(dm["id"], [c["id"] for c in listed])
