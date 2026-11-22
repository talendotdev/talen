from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from workspaces.models import Member, ProfileField, ProfileValue
from workspaces.services import create_workspace

User = get_user_model()
HTMX = {"headers": {"HX-Request": "true"}}


class ProfileTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", first_name="Alice")
        cls.bob = User.objects.create_user("bob")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.alice_member = cls.workspace.members.get(user=cls.alice)  # Owner.
        cls.bob_member = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.bob, display_name="bob")
        cls.agent = Member.objects.create(workspace=cls.workspace, kind="agent", display_name="Scout")
        cls.pronouns = ProfileField.objects.create(workspace=cls.workspace, label="Pronouns", kind="text", position=0)
        cls.birthday = ProfileField.objects.create(workspace=cls.workspace, label="Birthday", kind="date", position=1)
        cls.site = ProfileField.objects.create(workspace=cls.workspace, label="Website", kind="link", position=2)

    def url(self, name: str, member: Member | None = None) -> str:
        kwargs = {"slug": "acme"}
        if member:
            kwargs["member_id"] = member.pk
        return reverse(f"workspaces:{name}", kwargs=kwargs)

    async def test_edit_own_profile(self):
        await self.async_client.aforce_login(self.bob)
        form = await self.async_client.get(self.url("profile_edit", self.bob_member), **HTMX)
        self.assertContains(form, "Pronouns")
        self.assertContains(form, 'type="date"')
        response = await self.async_client.post(
            self.url("profile_edit", self.bob_member),
            {
                "display_name": "Bobby",
                "full_name": "Bob Okafor",
                "title": "Backend 🚀",
                "managers": [self.alice_member.pk],
                f"field_{self.pronouns.pk}": "he/him **always**",
                f"field_{self.birthday.pk}": "1990-04-01",
                f"field_{self.site.pk}": "bob.dev",
            },
            **HTMX,
        )
        self.assertEqual(response.headers["HX-Refresh"], "true")
        bob = await Member.objects.aget(pk=self.bob_member.pk)
        self.assertEqual((bob.display_name, bob.full_name, bob.title), ("Bobby", "Bob Okafor", "Backend 🚀"))
        self.assertEqual([m.pk async for m in bob.managers.all()], [self.alice_member.pk])
        self.assertEqual(
            {v.field_id: v.value async for v in ProfileValue.objects.filter(member=bob)},
            {self.pronouns.pk: "he/him **always**", self.birthday.pk: "1990-04-01", self.site.pk: "https://bob.dev"},
        )

        pane = await self.async_client.get(self.url("profile", self.bob_member), **HTMX)
        self.assertContains(pane, "<strong>always</strong>")
        self.assertContains(pane, "April 1, 1990")
        self.assertContains(pane, 'href="https://bob.dev"')
        self.assertContains(pane, "Manager")
        alice_pane = await self.async_client.get(self.url("profile", self.alice_member), **HTMX)
        self.assertContains(alice_pane, "Direct reports")
        self.assertContains(alice_pane, "Bobby")

        # Clearing a field deletes its value.
        await self.async_client.post(self.url("profile_edit", self.bob_member), {"display_name": "Bobby"}, **HTMX)
        self.assertFalse(await ProfileValue.objects.filter(member=bob).aexists())
        self.assertFalse(await bob.managers.aexists())

    async def test_invalid_values_rerender_the_form(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(
            self.url("profile_edit", self.bob_member), {"display_name": "", f"field_{self.birthday.pk}": "soon"}, **HTMX
        )
        self.assertContains(response, "This field is required.")
        self.assertContains(response, "Enter a valid date.")
        self.assertNotContains(response, "<dialog")

    async def test_who_can_edit(self):
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(self.url("profile_edit", self.alice_member), **HTMX)).status_code, 403)
        self.assertEqual((await self.async_client.get(self.url("profile_edit", self.agent), **HTMX)).status_code, 403)
        await self.async_client.aforce_login(self.alice)  # Admins edit agents' profiles.
        self.assertEqual((await self.async_client.get(self.url("profile_edit", self.agent), **HTMX)).status_code, 200)
        self.assertEqual((await self.async_client.get(self.url("profile_edit", self.bob_member), **HTMX)).status_code, 403)

    async def test_card_shows_title_and_local_time(self):
        self.bob_member.title, self.bob_member.timezone = "Designer", "Asia/Tokyo"
        await self.bob_member.asave()
        await self.async_client.aforce_login(self.alice)
        card = await self.async_client.get(self.url("profile_card", self.bob_member), **HTMX)
        self.assertContains(card, "Designer")
        self.assertContains(card, "local time")
        self.assertContains(card, "View profile")
        response = await self.async_client.get(reverse("workspaces:profile_card", kwargs={"slug": "acme", "member_id": 999999}), **HTMX)
        self.assertEqual(response.status_code, 404)

    async def test_timezone_is_recorded_from_the_browser(self):
        await self.async_client.aforce_login(self.bob)
        self.async_client.cookies["tz"] = "Europe/Paris"
        await self.async_client.get(reverse("chat:workspace_home", kwargs={"slug": "acme"}), follow=True)
        self.assertEqual((await Member.objects.aget(pk=self.bob_member.pk)).timezone, "Europe/Paris")
        self.async_client.cookies["tz"] = "Not/AZone"
        await self.async_client.get(reverse("chat:workspace_home", kwargs={"slug": "acme"}), follow=True)
        self.assertEqual((await Member.objects.aget(pk=self.bob_member.pk)).timezone, "Europe/Paris")


class ProfileFieldAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice")
        cls.bob = User.objects.create_user("bob")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        Member.objects.create(workspace=cls.workspace, kind="human", user=cls.bob, display_name="bob")

    def post(self, data):
        return self.async_client.post(reverse("workspaces:profile_fields", kwargs={"slug": "acme"}), data, **HTMX)

    async def labels(self) -> list[str]:
        return [f.label async for f in ProfileField.objects.filter(workspace=self.workspace)]

    async def test_add_reorder_delete(self):
        await self.async_client.aforce_login(self.alice)
        await self.post({"action": "add", "label": "Team", "kind": "text"})
        response = await self.post({"action": "add", "label": "Start date", "kind": "date"})
        self.assertContains(response, 'id="profile-fields-body"')
        self.assertEqual(await self.labels(), ["Team", "Start date"])
        second = await ProfileField.objects.aget(label="Start date")
        await self.post({"action": "up", "field": second.pk})
        self.assertEqual(await self.labels(), ["Start date", "Team"])
        await self.post({"action": "delete", "field": second.pk})
        self.assertEqual(await self.labels(), ["Team"])

    async def test_members_cannot_manage_fields(self):
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.post({"action": "add", "label": "x", "kind": "text"})).status_code, 403)
