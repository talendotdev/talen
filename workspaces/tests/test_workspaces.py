from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse

from chat.models import ConversationMember, Message, Reaction
from workspaces.models import Member, Workspace
from workspaces.services import create_workspace

User = get_user_model()


class CreateWorkspaceTests(TestCase):
    def test_creator_becomes_owner(self):
        user = User.objects.create_user("alice", first_name="Alice", last_name="Nguyen")
        workspace = create_workspace(user=user, name="Acme Rockets")
        self.assertEqual(workspace.slug, "acme-rockets")
        member = workspace.members.get()
        self.assertEqual(
            (member.user, member.kind, member.role, member.display_name),
            (user, Member.Kind.HUMAN, Member.Role.OWNER, "Alice Nguyen"),
        )

    def test_slugs_are_unique(self):
        user = User.objects.create_user("alice")
        slugs = [create_workspace(user=user, name="Acme").slug for _ in range(3)]
        self.assertEqual(slugs, ["acme", "acme-2", "acme-3"])

    def test_display_name_falls_back_to_username(self):
        user = User.objects.create_user("alice")
        self.assertEqual(create_workspace(user=user, name="X").members.get().display_name, "alice")


class MemberConstraintTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("alice")
        cls.workspace = Workspace.objects.create(name="W", slug="w")

    def assert_rejected(self, **fields):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Member.objects.create(workspace=self.workspace, display_name="x", **fields)

    def test_human_needs_user(self):
        self.assert_rejected(kind=Member.Kind.HUMAN)

    def test_agent_cannot_have_user(self):
        self.assert_rejected(kind=Member.Kind.AGENT, user=self.user)

    def test_one_member_per_user(self):
        Member.objects.create(workspace=self.workspace, kind=Member.Kind.HUMAN, user=self.user, display_name="a")
        self.assert_rejected(kind=Member.Kind.HUMAN, user=self.user)

    def test_many_agents_allowed(self):
        for name in ("Scout", "Builder"):
            Member.objects.create(workspace=self.workspace, kind=Member.Kind.AGENT, display_name=name)
        self.assertEqual(self.workspace.members.count(), 2)


class WorkspaceViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice")
        cls.bob = User.objects.create_user("bob")
        cls.acme = create_workspace(user=cls.alice, name="Acme")
        Member.objects.create(workspace=cls.acme, kind=Member.Kind.AGENT, display_name="Scout")

    async def test_member_is_sent_to_general(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.acme.get_absolute_url())
        self.assertEqual(response.status_code, 302)
        self.assertRegex(response["Location"], r"^/w/acme/C[0-9A-Z]{10}/$")

    async def test_non_member_gets_404(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.acme.get_absolute_url())
        self.assertEqual(response.status_code, 404)

    async def test_create_workspace(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(reverse("workspaces:new"), {"name": "Bob's Lab"})
        workspace = await Workspace.objects.aget(slug="bobs-lab")
        self.assertRedirects(response, workspace.get_absolute_url(), fetch_redirect_response=False)
        self.assertTrue(await workspace.members.filter(user=self.bob, role=Member.Role.OWNER).aexists())

    async def test_index_without_workspaces_goes_to_create(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(reverse("index"))
        self.assertRedirects(response, reverse("workspaces:new"), fetch_redirect_response=False)

    async def test_index_with_one_workspace_opens_it(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(reverse("index"))
        self.assertRedirects(response, self.acme.get_absolute_url(), fetch_redirect_response=False)

    async def test_index_reopens_last_workspace(self):
        other = await Workspace.objects.acreate(name="Zeta", slug="zeta")
        await Member.objects.acreate(workspace=other, kind=Member.Kind.HUMAN, user=self.alice, display_name="a")
        await self.async_client.aforce_login(self.alice)

        response = await self.async_client.get(reverse("index"))
        self.assertRedirects(response, reverse("workspaces:list"), fetch_redirect_response=False)

        await self.async_client.get(other.get_absolute_url())
        response = await self.async_client.get(reverse("index"))
        self.assertRedirects(response, other.get_absolute_url(), fetch_redirect_response=False)


class SeedCommandTests(TestCase):
    @override_settings(DEBUG=True)
    def test_seed_is_idempotent(self):
        for _ in range(2):
            call_command("seed", stdout=StringIO())
        workspace = Workspace.objects.get(slug="demo")
        self.assertEqual(workspace.members.filter(kind=Member.Kind.HUMAN).count(), 2)
        self.assertEqual(workspace.members.filter(kind=Member.Kind.AGENT).count(), 2)
        self.assertEqual(workspace.conversations.filter(kind="channel").count(), 3)
        self.assertEqual(workspace.conversations.filter(kind="dm").count(), 2)
        self.assertEqual(Message.objects.filter(conversation__workspace=workspace).count(), 19)
        self.assertEqual(Reaction.objects.filter(message__conversation__workspace=workspace).count(), 8)
        # Every member, human or agent, is in every seeded channel, plus two members per DM.
        self.assertEqual(ConversationMember.objects.filter(conversation__workspace=workspace).count(), 12 + 4)
        self.assertTrue(User.objects.get(username="alice").check_password("password"))

    def test_seed_refuses_without_debug(self):
        with self.assertRaises(CommandError):
            call_command("seed", stdout=StringIO())
