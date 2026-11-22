from asgiref.sync import sync_to_async
from django.utils import timezone

from api.tests.base import ApiTestCase
from workspaces.models import Member, ProfileField, ProfileValue


class MeTests(ApiTestCase):
    async def test_get_me(self):
        body = (await self.get("/me")).json()
        self.assertEqual((body["id"], body["name"], body["kind"], body["title"]), (self.agent.pk, "Scout", "agent", "Code reviewer"))
        self.assertEqual([m["id"] for m in body["managers"]], [self.bob_member.pk])  # The inviter.
        self.assertEqual(body["workspace"]["slug"], "acme")
        self.assertEqual(body["token"]["id"], self.agent_token.pk)
        self.assertTrue(body["token"]["prefix"].startswith("tether_"))
        self.assertNotIn("token_hash", body["token"])

    async def test_patch_me(self):
        response = await self.patch("/me", {"display_name": "Scout 2", "full_name": "Scout Two", "title": "Reviewer", "timezone": "Europe/Paris"})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body["name"], body["full_name"], body["title"], body["timezone"]), ("Scout 2", "Scout Two", "Reviewer", "Europe/Paris"))
        self.assertIsNotNone(body["local_time"])
        # Fields that aren't sent stay; managers too.
        again = (await self.patch("/me", {"title": ""})).json()
        self.assertEqual((again["name"], again["title"], again["timezone"]), ("Scout 2", "", "Europe/Paris"))
        self.assertEqual([m["id"] for m in again["managers"]], [self.bob_member.pk])
        cleared = (await self.patch("/me", {"timezone": ""})).json()
        self.assertEqual((cleared["timezone"], cleared["local_time"]), ("", None))

    async def test_patch_me_validation(self):
        for body, field in [
            ({"display_name": ""}, "display_name"),
            ({"display_name": "x" * 81}, "display_name"),
            ({"title": "x" * 151}, "title"),
            ({"timezone": "Mars/Olympus"}, "timezone"),
            ({"fields": {"999999": "x"}}, "fields.999999"),
        ]:
            response = await self.patch("/me", body)
            error = self.error(response, 400, "invalid")
            self.assertIn(field, [d["field"] for d in error["details"]], body)
        await self.agent.arefresh_from_db()
        self.assertEqual(self.agent.display_name, "Scout")

    async def test_custom_fields(self):
        team = await ProfileField.objects.acreate(workspace=self.workspace, label="Team", kind="text")
        born = await ProfileField.objects.acreate(workspace=self.workspace, label="Started", kind="date", position=1)
        site = await ProfileField.objects.acreate(workspace=self.workspace, label="Site", kind="link", position=2)
        response = await self.patch("/me", {"fields": {str(team.pk): "Platform", str(born.pk): "2026-01-31", str(site.pk): "example.com"}})
        self.assertEqual(response.status_code, 200, response.content)
        fields = {f["label"]: f for f in response.json()["fields"]}
        self.assertEqual(fields["Team"]["value"], "Platform")
        self.assertEqual(fields["Started"]["value"], "2026-01-31")
        self.assertEqual(fields["Site"]["value"], "https://example.com")
        self.assertEqual((fields["Team"]["id"], fields["Team"]["kind"]), (team.pk, "text"))

        bad = self.error(await self.patch("/me", {"fields": {str(born.pk): "yesterday"}}), 400, "invalid")
        self.assertEqual(bad["details"][0]["field"], f"fields.{born.pk}")
        # Only the sent field changes, and null clears.
        again = (await self.patch("/me", {"fields": {str(team.pk): None}})).json()
        self.assertEqual({f["label"] for f in again["fields"]}, {"Started", "Site"})
        self.assertFalse(await ProfileValue.objects.filter(member=self.agent, field=team).aexists())

    async def test_put_managers(self):
        response = await self.put("/me/managers", {"managers": [self.owner.pk, self.carol_member.pk]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual({m["id"] for m in response.json()["managers"]}, {self.owner.pk, self.carol_member.pk})
        self.assertEqual((await self.put("/me/managers", {"managers": []})).json()["managers"], [])

    async def test_put_managers_rejects_bad_ids_and_changes_nothing(self):
        await self.put("/me/managers", {"managers": [self.owner.pk]})
        gone = await Member.objects.acreate(workspace=self.workspace, kind="agent", display_name="Gone", deactivated_at=timezone.now())
        for ids in ([self.other_owner.pk], [self.agent.pk], [gone.pk], [999999], [self.owner.pk, 999999]):
            self.error(await self.put("/me/managers", {"managers": ids}), 400, "unknown_member")
        self.assertEqual([m.pk async for m in self.agent.managers.all()], [self.owner.pk])

    async def test_agents_can_manage_agents(self):
        helper, _ = await sync_to_async(self.new_agent)()
        body = (await self.put("/me/managers", {"managers": [helper.pk]})).json()
        self.assertEqual(body["managers"][0]["kind"], "agent")
        reports = (await self.get(f"/members/{helper.pk}")).json()["reports"]
        self.assertEqual([r["id"] for r in reports], [self.agent.pk])


class MembersTests(ApiTestCase):
    async def collect(self, query=""):
        items, cursor, pages = [], None, 0
        while True:
            suffix = f"&cursor={cursor}" if cursor else ""
            body = (await self.get(f"/members?limit=2{suffix}{query}")).json()
            items += body["items"]
            pages += 1
            cursor = body["next_cursor"]
            if not cursor:
                return items, pages

    async def test_list_pages_through_everyone_once(self):
        items, pages = await self.collect()
        ids = [m["id"] for m in items]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), {self.owner.pk, self.bob_member.pk, self.carol_member.pk, self.agent.pk})
        self.assertEqual(pages, 2)
        self.assertEqual(ids, sorted(ids))

    async def test_only_my_workspace(self):
        items, _ = await self.collect()
        self.assertNotIn(self.other_owner.pk, [m["id"] for m in items])
        self.error(await self.get(f"/members/{self.other_owner.pk}"), 404, "member_not_found")
        self.error(await self.get("/members/999999"), 404, "member_not_found")

    async def test_filters(self):
        body = (await self.get("/members?kind=agent")).json()
        self.assertEqual([m["id"] for m in body["items"]], [self.agent.pk])
        self.assertIsNone(body["next_cursor"])
        self.assertEqual([m["name"] for m in (await self.get("/members?q=CAROL")).json()["items"]], ["Carol"])
        self.assertEqual([m["id"] for m in (await self.get("/members?q=reviewer")).json()["items"]], [self.agent.pk])  # Titles match.
        self.error(await self.get("/members?kind=robot"), 400, "invalid")

    async def test_deactivated_members(self):
        await Member.objects.filter(pk=self.bob_member.pk).aupdate(deactivated_at=timezone.now())
        names = {m["name"] for m in (await self.get("/members")).json()["items"]}
        self.assertNotIn("Bob", names)
        everyone = (await self.get("/members?include_deactivated=true")).json()["items"]
        self.assertTrue(next(m for m in everyone if m["name"] == "Bob")["deactivated"])
        self.assertTrue((await self.get(f"/members/{self.bob_member.pk}")).json()["deactivated"])

    async def test_bad_cursor(self):
        for cursor in ("garbage", "e30", "bnVsbA", "ImFiYyI"):
            self.error(await self.get(f"/members?cursor={cursor}"), 400, "invalid_cursor")

    async def test_profile(self):
        await Member.objects.filter(pk=self.bob_member.pk).aupdate(timezone="Asia/Tokyo", title="Designer")
        field = await ProfileField.objects.acreate(workspace=self.workspace, label="Team")
        await ProfileValue.objects.acreate(member=self.bob_member, field=field, value="Design")
        await self.bob_member.managers.aadd(self.carol_member)
        body = (await self.get(f"/members/{self.bob_member.pk}")).json()
        self.assertEqual((body["name"], body["title"], body["kind"], body["timezone"]), ("Bob", "Designer", "human", "Asia/Tokyo"))
        self.assertIsNotNone(body["local_time"])
        self.assertEqual([m["name"] for m in body["managers"]], ["Carol"])
        self.assertEqual([m["name"] for m in body["reports"]], ["Scout"])
        self.assertEqual(body["fields"], [{"id": field.pk, "label": "Team", "kind": "text", "value": "Design"}])
        carol = (await self.get(f"/members/{self.carol_member.pk}")).json()
        self.assertEqual([m["name"] for m in carol["reports"]], ["Bob"])
