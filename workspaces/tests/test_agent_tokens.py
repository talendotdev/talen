"""Managing an agent: its managers and admins edit its profile and handle its API tokens."""

import re

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from api import tokens
from api.models import AgentToken
from workspaces.models import Invite, Member
from workspaces.services import accept_agent_invite, create_workspace

User = get_user_model()
HTMX = {"headers": {"HX-Request": "true"}}


class AgentTokenViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner_user = User.objects.create_user("olivia")
        cls.workspace = create_workspace(user=cls.owner_user, name="Acme")
        cls.owner = cls.workspace.members.get()
        cls.users = {name: User.objects.create_user(name) for name in ("manny", "max", "ada")}
        cls.manny = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.users["manny"], display_name="Manny")
        cls.max = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.users["max"], display_name="Max")
        cls.ada = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.users["ada"], display_name="Ada", role="admin")
        invite = Invite.objects.create(workspace=cls.workspace, kind="agent", name="Scout", created_by=cls.manny)
        cls.agent, cls.raw = accept_agent_invite(token=invite.token)
        cls.token = cls.agent.tokens.get()

    def url(self, name, **kwargs):
        return reverse(f"workspaces:{name}", kwargs={"slug": "acme", "member_id": self.agent.pk, **kwargs})

    async def as_user(self, user):
        await self.async_client.aforce_login(user)

    async def test_manager_sees_tokens_on_the_profile(self):
        await self.as_user(self.users["manny"])
        pane = await self.async_client.get(self.url("profile"), **HTMX)
        self.assertContains(pane, "API tokens")
        self.assertContains(pane, self.token.prefix)
        self.assertContains(pane, "never used")
        self.assertContains(pane, self.url("agent_token_revoke", token_id=self.token.pk))
        self.assertContains(pane, "Edit profile")
        self.assertContains(pane, "Manny")  # Listed as its manager.

    async def test_admins_and_owner_too(self):
        for user in (self.users["ada"], self.owner_user):
            await self.as_user(user)
            self.assertContains(await self.async_client.get(self.url("profile"), **HTMX), "API tokens")

    async def test_other_members_see_no_tokens_and_cannot_use_the_views(self):
        await self.as_user(self.users["max"])
        pane = await self.async_client.get(self.url("profile"), **HTMX)
        self.assertNotContains(pane, "API tokens")
        self.assertNotContains(pane, self.token.prefix)
        self.assertNotContains(pane, "Edit profile")
        self.assertEqual((await self.async_client.get(self.url("agent_tokens"), **HTMX)).status_code, 403)
        self.assertEqual((await self.async_client.post(self.url("agent_tokens"), **HTMX)).status_code, 403)
        revoke = await self.async_client.post(self.url("agent_token_revoke", token_id=self.token.pk), **HTMX)
        self.assertEqual(revoke.status_code, 403)
        await self.token.arefresh_from_db()
        self.assertIsNone(self.token.revoked_at)
        self.assertEqual(await AgentToken.objects.filter(member=self.agent).acount(), 1)

    async def test_profile_editing_follows_management(self):
        edit = self.url("profile_edit")
        await self.as_user(self.users["max"])
        self.assertEqual((await self.async_client.get(edit, **HTMX)).status_code, 403)
        await self.as_user(self.users["manny"])
        self.assertEqual((await self.async_client.get(edit, **HTMX)).status_code, 200)
        saved = await self.async_client.post(edit, {"display_name": "Scout 2", "full_name": "", "title": "Reviewer", "managers": [str(self.manny.pk)]}, **HTMX)
        self.assertEqual(saved.status_code, 200)  # HX-Refresh
        self.assertEqual(saved.headers.get('HX-Refresh'), 'true')
        await self.agent.arefresh_from_db()
        self.assertEqual((self.agent.display_name, self.agent.title), ("Scout 2", "Reviewer"))
        # Not a manager any more: no access.
        await sync_to_async(self.agent.managers.clear)()
        self.assertEqual((await self.async_client.get(edit, **HTMX)).status_code, 403)

    async def test_new_token_is_shown_once_and_works(self):
        await self.as_user(self.users["manny"])
        response = await self.async_client.post(self.url("agent_tokens"), **HTMX)
        self.assertContains(response, "It won't be shown again")
        raw = re.search(r'value="(tether_[^"]+)"', response.content.decode()).group(1)
        self.assertContains(response, f'data-copy="{raw}"')
        stored = await AgentToken.objects.aget(token_hash=tokens.hash_token(raw))
        self.assertEqual((stored.member_id, stored.created_by_id), (self.agent.pk, self.manny.pk))
        self.assertNotIn(raw, (stored.token_hash, stored.prefix))
        self.assertIsNotNone(await tokens.verify(raw))
        # Listing again doesn't show it.
        again = await self.async_client.get(self.url("agent_tokens"), **HTMX)
        self.assertNotContains(again, raw)
        self.assertContains(again, stored.prefix)
        # Both tokens work: making one doesn't revoke the other.
        self.assertIsNotNone(await tokens.verify(self.raw))

    async def test_revoke(self):
        await self.as_user(self.users["ada"])
        response = await self.async_client.post(self.url("agent_token_revoke", token_id=self.token.pk), **HTMX)
        self.assertContains(response, "revoked")
        self.assertNotContains(response, self.url("agent_token_revoke", token_id=self.token.pk))
        self.assertIsNone(await tokens.verify(self.raw))
        # Someone else's token id for another member is a 404.
        other, _ = await sync_to_async(tokens.issue)(self.manny)
        missing = await self.async_client.post(self.url("agent_token_revoke", token_id=other.pk), **HTMX)
        self.assertEqual(missing.status_code, 404)

    async def test_humans_have_no_tokens(self):
        await self.as_user(self.owner_user)
        url = reverse("workspaces:agent_tokens", kwargs={"slug": "acme", "member_id": self.max.pk})
        self.assertEqual((await self.async_client.post(url, **HTMX)).status_code, 404)

    async def test_agent_in_another_workspace_is_404(self):
        outsider = await User.objects.acreate(username="zed")
        other = await sync_to_async(create_workspace)(user=outsider, name="Other")
        await self.as_user(outsider)
        url = reverse("workspaces:agent_tokens", kwargs={"slug": other.slug, "member_id": self.agent.pk})
        self.assertEqual((await self.async_client.get(url, **HTMX)).status_code, 404)
