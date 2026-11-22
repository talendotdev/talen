from chat.models import Reaction
from chat.services import channels

from api.tests.test_messages import MessageTestCase


class ReactionTests(MessageTestCase):
    async def seed(self):
        channel, url = await self.setUp_channel()
        sent = await self.say(channel, "react to me")
        return channel, f"{url}/{sent.ts}/reactions", sent

    async def test_put_is_idempotent_and_delete_too(self):
        channel, url, sent = await self.seed()
        first = (await self.put(f"{url}/%F0%9F%91%8D", None)).json()
        self.assertEqual((first["emoji"], first["changed"]), ("👍", True))
        self.assertEqual(first["reactions"], [{"emoji": "👍", "count": 1, "members": [self.agent.pk], "names": ["Scout"]}])
        second = (await self.put(f"{url}/%F0%9F%91%8D", None)).json()
        self.assertFalse(second["changed"])
        self.assertEqual(second["reactions"][0]["count"], 1)
        self.assertEqual(await Reaction.objects.filter(message=sent).acount(), 1)
        gone = (await self.send("delete", f"{url}/%F0%9F%91%8D")).json()
        self.assertEqual((gone["changed"], gone["reactions"]), (True, []))
        self.assertFalse((await self.send("delete", f"{url}/%F0%9F%91%8D")).json()["changed"])

    async def test_shortcodes(self):
        channel, url, sent = await self.seed()
        for form in (":tada:", "%3Atada%3A", "tada"):
            body = (await self.put(f"{url}/{form}", None)).json()
            self.assertEqual(body["emoji"], "🎉", form)
        self.assertEqual(await Reaction.objects.filter(message=sent, emoji="🎉").acount(), 1)
        self.assertEqual((await self.send("delete", f"{url}/:tada:")).json()["changed"], True)

    async def test_unknown_emoji(self):
        channel, url, sent = await self.seed()
        for bad in (":nope_not_real:", "zzz_no", "xx"):
            self.error(await self.put(f"{url}/{bad}", None), 400, "unknown_emoji")
        self.error(await self.send("delete", f"{url}/:nope:"), 400, "unknown_emoji")

    async def test_list_shows_who_reacted(self):
        channel, url, sent = await self.seed()
        await channels.join_channel(actor=self.owner, channel=channel)
        await self.put(f"{url}/%F0%9F%91%8D", None)
        from chat.services import messages

        await messages.add_reaction(actor=self.owner, message=await self.fetch(sent), emoji="👍")
        await messages.add_reaction(actor=self.owner, message=await self.fetch(sent), emoji="🎉")
        body = (await self.get(url)).json()
        self.assertEqual([(r["emoji"], r["count"], r["members"], r["names"]) for r in body],
                         [("👍", 2, [self.agent.pk, self.owner.pk], ["Scout", self.owner.display_name]), ("🎉", 1, [self.owner.pk], [self.owner.display_name])])
        shown = (await self.get(f"/conversations/{channel.public_id}/messages/{sent.ts}")).json()
        self.assertEqual([(r["emoji"], r["count"], r["members"]) for r in shown["reactions"]], [("👍", 2, sorted([self.agent.pk, self.owner.pk])), ("🎉", 1, [self.owner.pk])])

    async def test_needs_membership_and_an_open_channel(self):
        public = await self.make_channel("elsewhere")
        sent = await self.say(public, "hi")
        url = f"/conversations/{public.public_id}/messages/{sent.ts}/reactions"
        self.error(await self.put(f"{url}/%F0%9F%91%8D", None), 403, "not_member")
        self.assertEqual((await self.get(url)).json(), [])  # Reading is open.
        channel, url, sent = await self.seed()
        await channels.set_archived(actor=self.bob_member, channel=channel, archived=True)
        self.error(await self.put(f"{url}/%F0%9F%91%8D", None), 403, "archived")

    async def test_unknown_message(self):
        channel, url, sent = await self.seed()
        self.error(await self.put(f"/conversations/{channel.public_id}/messages/1.000000/reactions/%F0%9F%91%8D", None), 404, "not_found")
