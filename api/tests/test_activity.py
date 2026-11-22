from chat.models import Activity
from chat.services import channels, messages

from api.tests.test_messages import MessageTestCase


class ActivityTests(MessageTestCase):
    async def seed(self):
        channel, url = await self.setUp_channel()
        mention = await self.say(channel, f"<@{self.agent.pk}> ping")
        mine = (await self.post(url, {"body": "my message"})).json()
        mine_row = await self.fetch(await channel.messages.aget(ts=mine["ts"]))
        await messages.add_reaction(actor=self.bob_member, message=mine_row, emoji="👍")
        await self.say(channel, "a reply", parent=mine_row)
        return channel, url, mention, mine

    async def test_list_filter_and_page(self):
        channel, url, mention, mine = await self.seed()
        items = (await self.get("/activity")).json()["items"]
        self.assertEqual([a["kind"] for a in items], ["reply", "reaction", "mention"])  # Newest first.
        by_kind = {a["kind"]: a for a in items}
        # Posting after the mention read the conversation's mentions, but not the thread or the reaction.
        self.assertEqual({k: a["read"] for k, a in by_kind.items()}, {"reply": False, "reaction": False, "mention": True})
        self.assertEqual(by_kind["mention"]["message"]["ts"], mention.ts)
        self.assertEqual(by_kind["mention"]["actor"]["name"], "Bob")
        self.assertEqual(by_kind["mention"]["conversation"], channel.public_id)
        self.assertEqual(by_kind["reaction"]["detail"], "👍")
        self.assertEqual(by_kind["reaction"]["message"]["reactions"][0]["emoji"], "👍")
        self.assertEqual(by_kind["reply"]["message"]["thread_ts"], mine["ts"])
        self.assertEqual([a["kind"] for a in (await self.get("/activity?kind=mention")).json()["items"]], ["mention"])
        first = (await self.get("/activity?limit=2")).json()
        rest = (await self.get(f"/activity?limit=2&cursor={first['next_cursor']}")).json()
        self.assertEqual([a["id"] for a in first["items"] + rest["items"]], [a["id"] for a in items])
        self.error(await self.get("/activity?kind=nope"), 400, "invalid")

    async def test_mark_read(self):
        channel, url, mention, mine = await self.seed()
        items = (await self.get("/activity")).json()["items"]
        one = (await self.post(f"/activity/{items[0]['id']}/read")).json()
        self.assertTrue(one["read"])
        self.assertEqual(len((await self.get("/activity?unread=true")).json()["items"]), 1)
        self.assertEqual((await self.post("/activity/read")).json(), {"marked": 1})
        self.assertEqual((await self.get("/activity?unread=true")).json()["items"], [])
        self.assertEqual((await self.post("/activity/read")).json(), {"marked": 0})
        self.error(await self.post("/activity/999999/read"), 404, "not_found")

    async def test_other_peoples_activity_is_404(self):
        channel, url, mention, mine = await self.seed()
        other, token = await self.sync_agent()
        row = await Activity.objects.filter(recipient=self.agent).afirst()
        self.error(await self.post(f"/activity/{row.pk}/read", raw=token), 404, "not_found")
        self.assertEqual((await self.get("/activity", raw=token)).json()["items"], [])

    async def sync_agent(self):
        from asgiref.sync import sync_to_async

        return await sync_to_async(self.new_agent)("Other")

    async def test_activity_from_a_channel_you_lost_access_to_is_hidden(self):
        private = await self.make_channel("secret", private=True, members=[self.agent])
        await self.say(private, f"<@{self.agent.pk}> classified")
        self.assertEqual(len((await self.get("/activity")).json()["items"]), 1)
        await channels.remove_member(actor=self.bob_member, channel=private, member_id=self.agent.pk)
        self.assertEqual((await self.get("/activity")).json()["items"], [])
        row = await Activity.objects.filter(recipient=self.agent).afirst()
        self.error(await self.post(f"/activity/{row.pk}/read"), 404, "not_found")
