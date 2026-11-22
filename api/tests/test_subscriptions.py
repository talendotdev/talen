import importlib

from asgiref.sync import sync_to_async
from chat.services import get_or_create_dm
from django.apps import apps

from api.models import Subscription
from api.subscriptions import DEFAULTS, KINDS, clean_kinds, matches_kind
from api.tests.test_conversations import ConversationTestCase


class SubscriptionTests(ConversationTestCase):
    async def listing(self, raw=None):
        response = await self.get("/subscriptions", raw=raw)
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def test_redeeming_creates_the_default_subscriptions(self):
        subs = await self.listing()
        self.assertEqual(len(subs), len(DEFAULTS))
        self.assertTrue(all(s["default"] for s in subs))
        self.assertEqual([(s["kinds"], s["scope"], s["mine_only"]) for s in subs], [(d["kinds"], d["scope"], d.get("mine_only", False)) for d in DEFAULTS])
        _, raw = await sync_to_async(self.new_agent)("Another")
        self.assertEqual(len(await self.listing(raw)), len(DEFAULTS))

    async def test_crud(self):
        made = await self.post("/subscriptions", {"kinds": ["message.*", "reaction.added"], "scope": "joined", "mentions_only": True})
        self.assertEqual(made.status_code, 201, made.content)
        sub = made.json()
        self.assertEqual((sub["kinds"], sub["scope"], sub["conversations"], sub["mentions_only"], sub["mine_only"], sub["default"]), (["message.*", "reaction.added"], "joined", [], True, False, False))
        self.assertEqual((await self.get(f"/subscriptions/{sub['id']}")).json(), sub)
        patched = await self.patch(f"/subscriptions/{sub['id']}", {"kinds": ["*"], "mentions_only": False})
        self.assertEqual((patched.json()["kinds"], patched.json()["mentions_only"], patched.json()["scope"]), (["*"], False, "joined"))
        self.assertGreaterEqual(patched.json()["updated_at"], sub["updated_at"])
        deleted = await self.async_client.delete(f"/api/v1/subscriptions/{sub['id']}", headers=self.auth())
        self.assertEqual(deleted.status_code, 204)
        self.error(await self.get(f"/subscriptions/{sub['id']}"), 404, "not_found")
        # The defaults can go too.
        for s in await self.listing():
            self.assertEqual((await self.async_client.delete(f"/api/v1/subscriptions/{s['id']}", headers=self.auth())).status_code, 204)
        self.assertEqual(await self.listing(), [])

    async def test_kind_patterns_are_validated(self):
        self.error(await self.post("/subscriptions", {"kinds": ["message.nope"]}), 400, "unknown_kind")
        self.error(await self.post("/subscriptions", {"kinds": ["message.*", "banana.*"]}), 400, "unknown_kind")
        self.error(await self.post("/subscriptions", {"kinds": []}), 400, "invalid")
        self.error(await self.post("/subscriptions", {"kinds": ["message.created"], "scope": "nowhere"}), 400, "invalid")
        self.error(await self.post("/subscriptions", {"kinds": ["mmmmm"]}), 400, "unknown_kind")
        for pattern in ("*", "message.*", "task.lease_*", "mention", "reaction.to_you", "file.shared"):
            self.assertEqual((await self.post("/subscriptions", {"kinds": [pattern]})).status_code, 201, pattern)
        self.assertEqual(clean_kinds(["mention", "mention"]), ["mention"])
        self.assertTrue(matches_kind(["task.*"], "task.lease_expired"))
        self.assertFalse(matches_kind(["task.*"], "mention"))
        self.assertTrue(all(any(k == p for p in KINDS) for k in KINDS))

    async def test_conversations_must_be_readable(self):
        public = await self.make_channel("open")
        secret = await self.make_channel("hush", private=True, members=[self.owner])
        ok = await self.post("/subscriptions", {"kinds": ["message.*"], "scope": "conversations", "conversations": [public.public_id]})
        self.assertEqual(ok.json()["conversations"], [public.public_id])
        self.error(await self.post("/subscriptions", {"kinds": ["message.*"], "scope": "conversations", "conversations": [secret.public_id]}), 400, "unknown_conversation")
        self.error(await self.post("/subscriptions", {"kinds": ["message.*"], "scope": "conversations", "conversations": ["Cnope"]}), 400, "unknown_conversation")
        self.error(await self.post("/subscriptions", {"kinds": ["message.*"], "scope": "conversations"}), 400, "conversations_required")
        # The list is dropped for the other scopes, and a patch re-checks the combination.
        other = await self.post("/subscriptions", {"kinds": ["message.*"], "scope": "all", "conversations": [public.public_id]})
        self.assertEqual(other.json()["conversations"], [])
        self.error(await self.patch(f"/subscriptions/{other.json()['id']}", {"scope": "conversations"}), 400, "conversations_required")
        done = await self.patch(f"/subscriptions/{other.json()['id']}", {"scope": "conversations", "conversations": [public.public_id]})
        self.assertEqual(done.json()["conversations"], [public.public_id])
        dm = await sync_to_async(get_or_create_dm)(self.agent, self.bob_member)
        self.assertEqual((await self.post("/subscriptions", {"kinds": ["*"], "scope": "conversations", "conversations": [dm.public_id]})).status_code, 201)

    async def test_subscriptions_are_private_to_their_agent(self):
        helper, helper_raw = await sync_to_async(self.new_agent)("Helper")
        mine = (await self.listing())[0]
        self.error(await self.get(f"/subscriptions/{mine['id']}", raw=helper_raw), 404, "not_found")
        self.error(await self.patch(f"/subscriptions/{mine['id']}", {"kinds": ["*"]}, raw=helper_raw), 404, "not_found")
        self.assertEqual((await self.async_client.delete(f"/api/v1/subscriptions/{mine['id']}", headers=self.auth(helper_raw))).status_code, 404)
        self.error(await self.async_client.get("/api/v1/subscriptions"), 401, "unauthorized")

    async def test_there_is_a_limit(self):
        await Subscription.objects.abulk_create([Subscription(member=self.agent, kinds=["*"]) for _ in range(25 - len(DEFAULTS))])
        self.error(await self.post("/subscriptions", {"kinds": ["*"]}), 400, "too_many_subscriptions")

    async def test_the_migration_gives_earlier_agents_the_defaults(self):
        await Subscription.objects.all().adelete()
        migration = importlib.import_module("api.migrations.0002_subscriptions")
        await sync_to_async(migration.give_agents_defaults)(apps, None)
        self.assertEqual(await Subscription.objects.filter(member=self.agent, default=True).acount(), len(DEFAULTS))
        self.assertEqual(await Subscription.objects.filter(member=self.bob_member).acount(), 0)  # Only agents.
