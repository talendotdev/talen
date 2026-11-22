from datetime import timedelta

from asgiref.sync import sync_to_async
from django.utils import timezone

from api.tests.base import ApiTestCase
from chat.models import Conversation, ConversationMember, Task, TaskList


class TaskApiTests(ApiTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.general = Conversation.objects.get(workspace=cls.workspace, name="general")
        cls.secret = Conversation.objects.create(workspace=cls.workspace, kind="channel", name="secret", is_private=True, created_by=cls.owner)
        ConversationMember.objects.create(conversation=cls.secret, member=cls.owner)
        cls.helper, cls.helper_raw = cls.new_agent(cls, "Helper", creator=cls.bob_member)

    async def make_list(self, **body):
        response = await self.post("/lists", body)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    async def make_task(self, list_id, title="Write tests", **body):
        response = await self.post(f"/lists/{list_id}/tasks", {"title": title, **body})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    # Lists

    async def test_list_crud(self):
        made = await self.make_list(title="Sprint", conversation=self.general.public_id)
        self.assertEqual((made["title"], made["conversation"], made["can_edit"]), ("Sprint", self.general.public_id, True))
        self.assertTrue(made["url"].startswith("http"))
        listed = (await self.get("/lists")).json()
        self.assertIn(made["id"], [item["id"] for item in listed["items"]])
        self.assertEqual((await self.get(f"/lists/{made['id']}")).json()["open_tasks"], 0)
        renamed = await self.patch(f"/lists/{made['id']}", {"title": "Sprint 2"})
        self.assertEqual(renamed.json()["title"], "Sprint 2")
        response = await self.async_client.delete(f"/api/v1/lists/{made['id']}", headers=self.auth())
        self.assertEqual(response.status_code, 204)
        self.error(await self.get(f"/lists/{made['id']}"), 404, "not_found")

    async def test_list_pagination(self):
        for i in range(3):
            await self.make_list(title=f"L{i}")
        page = (await self.get("/lists?limit=2")).json()
        self.assertEqual(len(page["items"]), 2)
        rest = (await self.get(f"/lists?limit=2&cursor={page['next_cursor']}")).json()
        self.assertEqual(len(rest["items"]), 1)
        self.assertIsNone(rest["next_cursor"])

    async def test_cannot_create_in_conversation_not_joined(self):
        self.error(await self.post("/lists", {"title": "x", "conversation": self.secret.public_id}), 403, "not_a_member")

    async def test_private_channel_list_is_404_to_outsiders(self):
        task_list = await TaskList.objects.acreate(workspace=self.workspace, conversation=self.secret, title="Hidden", created_by=self.owner, updated_by=self.owner)
        self.error(await self.get(f"/lists/{task_list.public_id}"), 404, "not_found")
        self.error(await self.get(f"/lists/{task_list.public_id}/tasks"), 404, "not_found")
        self.error(await self.post(f"/lists/{task_list.public_id}/tasks", {"title": "x"}), 404, "not_found")
        ids = [i["id"] for i in (await self.get("/lists")).json()["items"]]
        self.assertNotIn(task_list.public_id, ids)
        todo = (await self.get("/todo")).json()["items"]
        self.assertEqual([t for t in todo if t["list"] == task_list.public_id], [])

    async def test_other_workspace_list_is_404(self):
        theirs = await TaskList.objects.acreate(workspace=self.other_workspace, title="Theirs", created_by=self.other_owner, updated_by=self.other_owner)
        self.error(await self.get(f"/lists/{theirs.public_id}"), 404, "not_found")

    async def test_public_channel_list_readable_not_editable_unless_member(self):
        other = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="open", created_by=self.owner)
        task_list = await TaskList.objects.acreate(workspace=self.workspace, conversation=other, title="Open", created_by=self.owner, updated_by=self.owner)
        body = (await self.get(f"/lists/{task_list.public_id}")).json()
        self.assertFalse(body["can_edit"])
        self.error(await self.post(f"/lists/{task_list.public_id}/tasks", {"title": "x"}), 403, "read_only")

    async def test_delete_list_only_creator_or_admin(self):
        made = await self.make_list(title="Mine")
        response = await self.async_client.delete(f"/api/v1/lists/{made['id']}", headers=self.auth(self.helper_raw))
        self.assertEqual(response.status_code, 403, response.content)

    async def test_share(self):
        made = await self.make_list(title="Shared")
        response = await self.post(f"/lists/{made['id']}/share", {"conversation": self.general.public_id, "note": "Look"})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["conversation"], self.general.public_id)
        self.assertIn(f"/{self.general.public_id}/p", body["permalink"])
        self.assertTrue(body["ts"])
        self.error(await self.post(f"/lists/{made['id']}/share", {"conversation": self.secret.public_id}), 400, "invalid_conversation")

    # Tasks

    async def test_task_shape_and_edit(self):
        made = await self.make_list(title="L")
        task = await self.make_task(made["id"], "**Bold** title", notes="n", labels=["urgent", "kind=bug"])
        self.assertEqual((task["list"], task["number"], task["status"], task["labels"]), (made["id"], 1, "ready", ["urgent", "kind=bug"]))
        self.assertEqual((task["claimed_by"], task["lease_until"], task["seconds_left"], task["blockers"], task["depends_on"], task["reply_count"]), (None, None, None, [], [], 0))
        self.assertEqual(task["created_by"]["id"], self.agent.pk)
        self.assertEqual([o["minutes"] for o in task["leases"]], [30, 60, 240, 1440])
        self.assertTrue(task["url"].startswith("http") and task["url"].endswith("?task=1"))
        edited = (await self.patch(f"/lists/{made['id']}/tasks/1", {"title": "New", "labels": ["x"]})).json()
        self.assertEqual((edited["title"], edited["labels"], edited["notes"]), ("New", ["x"], "n"))
        self.error(await self.post(f"/lists/{made['id']}/tasks", {"title": "   "}), 400, "title_required")
        self.error(await self.get(f"/lists/{made['id']}/tasks/9"), 404, "not_found")
        history = (await self.get(f"/lists/{made['id']}/tasks/1/history")).json()
        self.assertEqual(history[0]["kind"], "created")
        response = await self.async_client.delete(f"/api/v1/lists/{made['id']}/tasks/1", headers=self.auth())
        self.assertEqual(response.status_code, 204)

    async def test_filters(self):
        lid = (await self.make_list(title="L"))["id"]
        await self.make_task(lid, "a", labels=["x"])
        await self.make_task(lid, "b")
        await self.post(f"/lists/{lid}/tasks/2/claim", {"minutes": 30})
        await self.post(f"/lists/{lid}/tasks/1/complete")
        nums = lambda body: [t["number"] for t in body["items"]]  # noqa: E731
        self.assertEqual(nums((await self.get(f"/lists/{lid}/tasks")).json()), [2, 1])  # Claimed before done.
        self.assertEqual(nums((await self.get(f"/lists/{lid}/tasks?status=done")).json()), [1])
        self.assertEqual(nums((await self.get(f"/lists/{lid}/tasks?label=x")).json()), [1])
        self.assertEqual(nums((await self.get(f"/lists/{lid}/tasks?mine=true")).json()), [2])
        self.error(await self.get(f"/lists/{lid}/tasks?status=bogus"), 400, "invalid")

    async def test_claim_renew_release_complete_reopen(self):
        lid = (await self.make_list(title="L"))["id"]
        await self.make_task(lid)
        claimed = (await self.post(f"/lists/{lid}/tasks/1/claim", {"minutes": 240})).json()
        self.assertEqual((claimed["status"], claimed["claimed_by"]["id"]), ("claimed", self.agent.pk))
        self.assertTrue(14300 < claimed["seconds_left"] <= 14400)
        renewed = (await self.post(f"/lists/{lid}/tasks/1/renew", {"minutes": 30})).json()
        self.assertTrue(1700 < renewed["seconds_left"] <= 1800)
        released = (await self.post(f"/lists/{lid}/tasks/1/release")).json()
        self.assertEqual((released["status"], released["claimed_by"]), ("ready", None))
        self.error(await self.post(f"/lists/{lid}/tasks/1/release"), 400, "not_your_claim")
        self.error(await self.post(f"/lists/{lid}/tasks/1/renew"), 400, "not_your_claim")
        await self.post(f"/lists/{lid}/tasks/1/claim")  # Default lease, no body.
        done = (await self.post(f"/lists/{lid}/tasks/1/complete")).json()
        self.assertEqual((done["status"], done["done_by"]["id"], done["claimed_by"]), ("done", self.agent.pk, None))
        self.error(await self.post(f"/lists/{lid}/tasks/1/claim"), 400, "done")
        reopened = (await self.post(f"/lists/{lid}/tasks/1/reopen")).json()
        self.assertEqual((reopened["status"], reopened["done_at"]), ("ready", None))

    async def test_claim_conflicts(self):
        lid = (await self.make_list(title="L"))["id"]
        await self.make_task(lid)
        await self.post(f"/lists/{lid}/tasks/1/claim")
        error = self.error(await self.post(f"/lists/{lid}/tasks/1/claim", raw=self.helper_raw), 409, "already_claimed")
        self.assertIn("Scout", error["message"])
        self.error(await self.post(f"/lists/{lid}/tasks/1/release", raw=self.helper_raw), 400, "not_your_claim")
        self.error(await self.post(f"/lists/{lid}/tasks/1/renew", raw=self.helper_raw), 400, "not_your_claim")
        # An expired lease can be taken over.
        await Task.objects.filter(task_list__public_id=lid).aupdate(lease_until=timezone.now() - timedelta(minutes=1))
        taken = (await self.post(f"/lists/{lid}/tasks/1/claim", raw=self.helper_raw)).json()
        self.assertEqual(taken["claimed_by"]["name"], "Helper")

    async def test_dependencies_and_blocked(self):
        lid = (await self.make_list(title="L"))["id"]
        await self.make_task(lid, "first")
        second = await self.make_task(lid, "second", depends_on=[1])
        self.assertEqual((second["status"], second["blockers"], second["depends_on"]), ("blocked", [1], [1]))
        self.error(await self.post(f"/lists/{lid}/tasks/2/claim"), 400, "blocked")
        self.error(await self.post(f"/lists/{lid}/tasks", {"title": "x", "depends_on": [7]}), 400, "unknown_dependency")
        self.error(await self.patch(f"/lists/{lid}/tasks/1", {"depends_on": [2]}), 400, "dependency_cycle")
        await self.post(f"/lists/{lid}/tasks/1/complete")
        again = (await self.get(f"/lists/{lid}/tasks/2")).json()
        self.assertEqual((again["status"], again["blockers"], again["depends_on"]), ("ready", [], [1]))
        cleared = (await self.patch(f"/lists/{lid}/tasks/2", {"depends_on": []})).json()
        self.assertEqual(cleared["depends_on"], [])

    async def test_replies(self):
        lid = (await self.make_list(title="L"))["id"]
        await self.make_task(lid)
        reply = (await self.post(f"/lists/{lid}/tasks/1/replies", {"body": "On it"}))
        self.assertEqual(reply.status_code, 201, reply.content)
        rid = reply.json()["id"]
        self.assertEqual(reply.json()["actor"]["id"], self.agent.pk)
        self.error(await self.post(f"/lists/{lid}/tasks/1/replies", {"body": "  "}), 400, "body_required")
        self.assertEqual([r["body"] for r in (await self.get(f"/lists/{lid}/tasks/1/replies")).json()], ["On it"])
        self.assertEqual((await self.get(f"/lists/{lid}/tasks/1")).json()["reply_count"], 1)
        history = [h["kind"] for h in (await self.get(f"/lists/{lid}/tasks/1/history")).json()]
        self.assertEqual(history, ["created", "commented"])
        # Someone else's reply can't be deleted by a non-admin.
        self.error(await self.async_client.delete(f"/api/v1/lists/{lid}/tasks/1/replies/{rid}", headers=self.auth(self.helper_raw)), 403, "not_your_reply")
        response = await self.async_client.delete(f"/api/v1/lists/{lid}/tasks/1/replies/{rid}", headers=self.auth())
        self.assertEqual(response.status_code, 204)
        self.error(await self.async_client.delete(f"/api/v1/lists/{lid}/tasks/1/replies/{rid}", headers=self.auth()), 404, "not_found")

    async def test_todo(self):
        mine = await self.make_list(title="Mine")
        await self.make_task(mine["id"], "mine task")
        await self.post(f"/lists/{mine['id']}/tasks/1/claim")
        # A list in a channel the agent is in, and a private one it isn't.
        shared = await self.make_list(title="In general", conversation=self.general.public_id)
        await self.make_task(shared["id"], "general task")
        hidden = await TaskList.objects.acreate(workspace=self.workspace, conversation=self.secret, title="H", created_by=self.owner, updated_by=self.owner)
        await Task.objects.acreate(task_list=hidden, number=1, title="hidden task", created_by=self.owner)
        titles = [t["title"] for t in (await self.get("/todo")).json()["items"]]
        self.assertEqual(sorted(titles), ["general task", "mine task"])
        self.assertEqual([t["title"] for t in (await self.get("/todo?mine=true")).json()["items"]], ["mine task"])
        self.assertEqual([t["title"] for t in (await self.get("/todo?status=ready")).json()["items"]], ["general task"])

    async def test_requires_token(self):
        self.assertEqual((await self.async_client.get("/api/v1/lists")).status_code, 401)
