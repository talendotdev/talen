from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from chat.models import GENERAL_CHANNEL, Conversation, Message
from workspaces.models import Member, Workspace
from workspaces.permissions import Action, can
from workspaces.services import RuleError, change_role, create_workspace, set_active

User = get_user_model()
HTMX = {"headers": {"HX-Request": "true"}}
OWNER, ADMIN, MEMBER = Member.Role.OWNER, Member.Role.ADMIN, Member.Role.MEMBER


def member(pk, role=MEMBER, kind=Member.Kind.HUMAN, workspace_id=1, active=True):
    return Member(
        pk=pk, role=role, kind=kind, workspace_id=workspace_id, display_name=str(pk),
        deactivated_at=None if active else timezone.now(),
    )


class CanTests(SimpleTestCase):
    """The rules in workspaces.permissions, without the database."""

    owner, admin, alice, bob = member(1, OWNER), member(2, ADMIN), member(3), member(4)
    agent = member(5, kind=Member.Kind.AGENT)

    def channel(self, name="design", created_by=None):
        return Conversation(workspace_id=1, kind=Conversation.Kind.CHANNEL, name=name, created_by_id=created_by)

    def test_workspace_actions(self):
        table = {
            Action.DELETE_WORKSPACE: (True, False, False),
            Action.RENAME_WORKSPACE: (True, True, False),
            Action.MANAGE_MEMBERS: (True, True, False),
            Action.MANAGE_PROFILE_FIELDS: (True, True, False),
            Action.CREATE_CHANNEL: (True, True, True),
        }
        for action, expected in table.items():
            got = tuple(can(m, action) for m in (self.owner, self.admin, self.alice))
            self.assertEqual(got, expected, action)
        self.assertTrue(can(self.agent, Action.CREATE_CHANNEL))
        self.assertFalse(can(self.agent, Action.MANAGE_MEMBERS))

    def test_channel_actions(self):
        mine, theirs, general = self.channel(created_by=3), self.channel(created_by=4), self.channel(GENERAL_CHANNEL)
        channel_actions = (
            Action.EDIT_CHANNEL,
            Action.ARCHIVE_CHANNEL,
            Action.DELETE_CHANNEL,
            Action.CHANGE_PRIVACY,
            Action.REMOVE_FROM_CHANNEL,
        )
        for action in channel_actions:
            self.assertTrue(can(self.alice, action, mine), action)
            self.assertFalse(can(self.alice, action, theirs), action)
            self.assertTrue(can(self.admin, action, theirs), action)
        self.assertTrue(can(self.owner, Action.EDIT_CHANNEL, general))  # Its topic can change...
        self.assertFalse(can(self.owner, Action.ARCHIVE_CHANNEL, general))  # ...but it stays.
        for action in channel_actions[1:]:  # Everyone is always in #general, and it stays public.
            self.assertFalse(can(self.owner, action, general), action)
        dm = Conversation(workspace_id=1, kind=Conversation.Kind.DM, dm_key="1:2")
        self.assertFalse(can(self.owner, Action.EDIT_CHANNEL, dm))

    def test_profiles(self):
        self.assertTrue(can(self.alice, Action.EDIT_PROFILE, self.alice))
        self.assertFalse(can(self.alice, Action.EDIT_PROFILE, self.bob))
        self.assertFalse(can(self.owner, Action.EDIT_PROFILE, self.alice))  # Humans own their profiles...
        self.assertTrue(can(self.admin, Action.EDIT_PROFILE, self.agent))  # ...admins speak for agents.
        self.assertFalse(can(self.alice, Action.EDIT_PROFILE, self.agent))

    def test_manage_agent(self):
        """Admins, and the agent's managers, manage an agent's profile and tokens."""
        scout = member(6, kind=Member.Kind.AGENT)
        scout.manager_ids = frozenset({self.alice.pk})  # Alice manages Scout.
        other_agent = member(7, kind=Member.Kind.AGENT)
        other_agent.manager_ids = frozenset({self.alice.pk})
        for action in (Action.MANAGE_AGENT, Action.EDIT_PROFILE):
            self.assertTrue(can(self.owner, action, scout), action)
            self.assertTrue(can(self.admin, action, scout), action)
            self.assertTrue(can(self.alice, action, scout), action)  # Its manager.
            self.assertFalse(can(self.bob, action, scout), action)  # A plain member.
        self.assertFalse(can(scout, Action.MANAGE_AGENT, scout))  # Agents use /auth/rotate for themselves.
        self.assertTrue(can(scout, Action.EDIT_PROFILE, scout))
        self.assertFalse(can(other_agent, Action.MANAGE_AGENT, scout))  # Not a manager.
        scout.manager_ids = frozenset({other_agent.pk})  # An agent can manage another.
        self.assertTrue(can(other_agent, Action.MANAGE_AGENT, scout))
        # Humans have no tokens, and managing them stays with themselves and admins' own rules.
        self.assertFalse(can(self.owner, Action.MANAGE_AGENT, self.bob))
        self.assertFalse(can(self.alice, Action.EDIT_PROFILE, self.bob))

    def test_manage_agent_fails_closed(self):
        scout = member(6, kind=Member.Kind.AGENT)  # manager_ids not loaded.
        self.assertFalse(can(self.alice, Action.MANAGE_AGENT, scout))
        self.assertFalse(can(self.alice, Action.EDIT_PROFILE, scout))
        self.assertTrue(can(self.admin, Action.MANAGE_AGENT, scout))  # Admins don't need the list.

    def test_manage_agent_edges(self):
        scout = member(6, kind=Member.Kind.AGENT)
        scout.manager_ids = frozenset({3})
        gone = member(3, active=False)
        self.assertFalse(can(gone, Action.MANAGE_AGENT, scout))  # A deactivated manager.
        foreign = member(3, workspace_id=2)
        self.assertFalse(can(foreign, Action.MANAGE_AGENT, scout))
        scout.deactivated_at = timezone.now()
        self.assertFalse(can(self.alice, Action.EDIT_PROFILE, scout))  # Deactivated agents have no profile to edit...
        self.assertTrue(can(self.alice, Action.MANAGE_AGENT, scout))  # ...but their tokens can still be revoked.

    def test_documents(self):
        from chat.models import Canvas

        mine, theirs = Canvas(workspace_id=1, created_by_id=3), Canvas(workspace_id=1, created_by_id=4)
        self.assertTrue(can(self.alice, Action.DELETE_DOCUMENT, mine))
        self.assertFalse(can(self.alice, Action.DELETE_DOCUMENT, theirs))
        self.assertTrue(can(self.admin, Action.DELETE_DOCUMENT, theirs))

    def test_message_actions(self):
        mine = Message(author_id=3)
        self.assertTrue(can(self.alice, Action.EDIT_MESSAGE, mine))
        self.assertFalse(can(self.admin, Action.EDIT_MESSAGE, mine))  # Nobody edits other people's words.
        self.assertTrue(can(self.admin, Action.DELETE_MESSAGE, mine))
        self.assertFalse(can(self.bob, Action.DELETE_MESSAGE, mine))
        mine.deleted_at = timezone.now()
        self.assertFalse(can(self.alice, Action.EDIT_MESSAGE, mine))

    def test_roles(self):
        self.assertTrue(can(self.admin, Action.CHANGE_ROLE, self.alice, role=ADMIN))
        self.assertFalse(can(self.admin, Action.CHANGE_ROLE, self.alice, role=OWNER))  # Only owners make owners.
        self.assertFalse(can(self.admin, Action.CHANGE_ROLE, self.owner, role=MEMBER))
        self.assertTrue(can(self.owner, Action.CHANGE_ROLE, self.alice, role=OWNER))
        self.assertFalse(can(self.alice, Action.CHANGE_ROLE, self.bob, role=ADMIN))
        self.assertFalse(can(self.owner, Action.CHANGE_ROLE, self.agent, role=ADMIN))  # Agents stay members.
        self.assertFalse(can(self.owner, Action.CHANGE_ROLE, self.alice, role="superuser"))

    def test_deactivation(self):
        self.assertTrue(can(self.admin, Action.DEACTIVATE_MEMBER, self.alice))
        self.assertTrue(can(self.admin, Action.DEACTIVATE_MEMBER, self.agent))
        self.assertFalse(can(self.admin, Action.DEACTIVATE_MEMBER, self.owner))
        self.assertFalse(can(self.admin, Action.DEACTIVATE_MEMBER, self.admin))  # Not yourself.
        self.assertFalse(can(self.alice, Action.DEACTIVATE_MEMBER, self.bob))

    def test_inactive_and_foreign_members_can_do_nothing(self):
        self.assertFalse(can(member(9, OWNER, active=False), Action.CREATE_CHANNEL))
        self.assertFalse(can(None, Action.CREATE_CHANNEL))
        foreign = member(10, OWNER, workspace_id=2)
        self.assertFalse(can(foreign, Action.DELETE_MESSAGE, Message(author_id=3, conversation=self.channel())))
        self.assertFalse(can(foreign, Action.EDIT_CHANNEL, self.channel()))


class OwnerRuleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.owner = cls.workspace.members.get()

    def test_last_owner_cannot_step_down_or_leave(self):
        with self.assertRaises(RuleError):
            change_role(actor=self.owner, target=self.owner, role=MEMBER)

    def test_second_owner_allows_stepping_down(self):
        bob = Member.objects.create(
            workspace=self.workspace, kind="human", user=User.objects.create_user("bob"), display_name="Bob", role=OWNER
        )
        change_role(actor=self.owner, target=self.owner, role=MEMBER)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, MEMBER)
        with self.assertRaises(PermissionDenied):  # Alice is a member now.
            set_active(actor=self.owner, target=bob, active=False)

    def test_deactivated_owner_doesnt_count(self):
        bob = Member.objects.create(
            workspace=self.workspace, kind="human", user=User.objects.create_user("bob"), display_name="Bob", role=OWNER
        )
        set_active(actor=self.owner, target=bob, active=False)
        with self.assertRaises(RuleError):
            change_role(actor=self.owner, target=self.owner, role=MEMBER)


class AdminViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice, cls.bob = User.objects.create_user("alice"), User.objects.create_user("bob")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.owner = cls.workspace.members.get()
        cls.bob_member = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.bob, display_name="Bob")
        cls.agent = Member.objects.create(workspace=cls.workspace, kind="agent", display_name="Scout")

    def url(self, name, **kwargs):
        return reverse(f"workspaces:{name}", kwargs={"slug": "acme", **kwargs})

    async def test_members_modal_controls_depend_on_role(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("members"), **HTMX)
        self.assertContains(response, f'id="role-{self.bob_member.pk}"')
        self.assertNotContains(response, f'id="role-{self.agent.pk}"')  # Agents have one possible role.
        self.assertContains(response, self.url("member_active", member_id=self.agent.pk))

        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("members"), **HTMX)
        self.assertNotContains(response, "<select")
        self.assertContains(response, "Only owners and admins")

    async def test_change_role(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("member_role", member_id=self.bob_member.pk), {"role": ADMIN}, **HTMX)
        self.assertContains(response, f'id="member-row-{self.bob_member.pk}"')
        await self.bob_member.arefresh_from_db()
        self.assertEqual(self.bob_member.role, ADMIN)

        bad = await self.async_client.post(self.url("member_role", member_id=self.agent.pk), {"role": ADMIN}, **HTMX)
        self.assertEqual(bad.status_code, 403)

        last_owner = await self.async_client.post(self.url("member_role", member_id=self.owner.pk), {"role": MEMBER}, **HTMX)
        self.assertContains(last_owner, "at least one owner")

    async def test_members_cannot_manage(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(self.url("member_active", member_id=self.agent.pk), {"active": "0"}, **HTMX)
        self.assertEqual(response.status_code, 403)

    async def test_deactivated_members_lose_access_and_can_return(self):
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.url("member_active", member_id=self.bob_member.pk), {"active": "0"}, **HTMX)

        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get("/w/acme/")).status_code, 404)
        self.assertRedirects(await self.async_client.get("/"), reverse("workspaces:new"), fetch_redirect_response=False)

        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.url("member_active", member_id=self.bob_member.pk), {"active": "1"}, **HTMX)
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get("/w/acme/")).status_code, 302)

    async def test_rename_and_delete_workspace(self):
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(self.url("settings"), **HTMX)).status_code, 403)
        self.assertEqual((await self.async_client.post(self.url("delete"), {"confirm": "Acme"})).status_code, 403)

        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("settings"), {"name": "Acme Rockets"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], "/w/acme/")
        self.assertEqual((await Workspace.objects.aget()).name, "Acme Rockets")

        wrong = await self.async_client.post(self.url("delete"), {"confirm": "Acme"})
        self.assertEqual(wrong.status_code, 400)
        response = await self.async_client.post(self.url("delete"), {"confirm": "Acme Rockets"})
        self.assertRedirects(response, reverse("index"), fetch_redirect_response=False)
        self.assertFalse(await Workspace.objects.aexists())
        self.assertFalse(await Message.objects.aexists())
