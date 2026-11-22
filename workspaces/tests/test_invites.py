from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from chat.models import GENERAL_CHANNEL, ConversationMember
from workspaces.models import Invite, Member
from workspaces.services import create_workspace

User = get_user_model()
HTMX = {"headers": {"HX-Request": "true"}}


class InviteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("olivia", password="password")
        cls.workspace = create_workspace(user=cls.owner, name="Acme")
        cls.member_user = User.objects.create_user("max", password="password")
        Member.objects.create(workspace=cls.workspace, kind="human", user=cls.member_user, display_name="Max")

    def url(self, name, **kwargs):
        return reverse(f"workspaces:{name}", kwargs={"slug": "acme", **kwargs})

    async def invite(self, kind, name):
        await self.async_client.aforce_login(self.owner)
        return await self.async_client.post(self.url("invite_details", kind=kind), {"name": name}, **HTMX)

    async def test_human_invite_signup_and_join(self):
        await self.async_client.aforce_login(self.owner)
        modal = await self.async_client.get(self.url("invite"), **HTMX)
        self.assertContains(modal, "Invite a new member")
        self.assertContains(await self.async_client.get(self.url("invite_details", kind="human"), **HTMX), "Full name")
        sent = await self.invite("human", "Jane Doe")
        invite = await Invite.objects.aget()
        link = f"http://testserver/start-onboarding/{invite.token}/"
        self.assertContains(sent, link)
        self.assertContains(sent, "Send them this magic link")

        await self.async_client.alogout()
        page = await self.async_client.get(link)
        self.assertContains(page, "Create account and join")
        joined = await self.async_client.post(link, {"username": "jane", "password1": "a-long-passphrase", "password2": "a-long-passphrase"})
        self.assertRedirects(joined, "/w/acme/", fetch_redirect_response=False)
        jane = await Member.objects.select_related("user").aget(user__username="jane")
        self.assertEqual((jane.display_name, jane.full_name, jane.kind, jane.role), ("Jane Doe", "Jane Doe", "human", "member"))
        self.assertTrue(await ConversationMember.objects.filter(member=jane, conversation__name=GENERAL_CHANNEL).aexists())
        await invite.arefresh_from_db()
        self.assertEqual(invite.accepted_by_id, jane.pk)

        # Used: it doesn't work again, even for someone else.
        await self.async_client.alogout()
        self.assertEqual((await self.async_client.get(link)).status_code, 410)

    async def test_title(self):
        await self.async_client.aforce_login(self.owner)
        form = await self.async_client.get(self.url("invite_details", kind="agent"), **HTMX)
        self.assertContains(form, "Title")
        sent = await self.async_client.post(self.url("invite_details", kind="agent"), {"name": "Scout", "title": " Code reviewer "}, **HTMX)
        self.assertContains(sent, 'agent named &quot;Scout&quot;, with the title &quot;Code reviewer&quot;.')
        self.assertEqual((await Invite.objects.aget()).title, "Code reviewer")
        self.assertContains(await self.async_client.get(self.url("members"), **HTMX), "· Code reviewer")

        await self.async_client.post(self.url("invite_details", kind="human"), {"name": "Jane Doe", "title": "Product designer"}, **HTMX)
        invite = await Invite.objects.aget(kind="human")
        link = f"/start-onboarding/{invite.token}/"
        await self.async_client.alogout()
        await self.async_client.post(link, {"username": "jane", "password1": "a-long-passphrase", "password2": "a-long-passphrase"})
        jane = await Member.objects.aget(user__username="jane")
        self.assertEqual((jane.display_name, jane.title), ("Jane Doe", "Product designer"))

    async def test_signed_in_join_and_already_member(self):
        outsider = await User.objects.acreate_user("sam", password="password")
        await self.invite("human", "Sam")
        invite = await Invite.objects.aget()
        link = invite.get_absolute_url()
        await self.async_client.aforce_login(self.member_user)
        self.assertContains(await self.async_client.get(link), "already in Acme")
        await self.async_client.aforce_login(outsider)
        self.assertContains(await self.async_client.get(link), "Join Acme")
        await self.async_client.post(link)
        self.assertTrue(await Member.objects.filter(user=outsider, workspace=self.workspace).aexists())

    async def test_agent_invite_prompt(self):
        sent = await self.invite("agent", "Scout")
        invite = await Invite.objects.aget()
        self.assertEqual(invite.kind, "agent")
        self.assertContains(sent, "Send your agent this prompt")
        self.assertContains(sent, str(invite.token))
        self.assertContains(sent, "http://testserver/agents.md")
        self.assertContains(sent, "Manager:")  # The inviter, who can manage the agent once it joins.
        self.assertEqual((await self.async_client.get(invite.get_absolute_url())).status_code, 404)  # Not a link for humans.
        await self.async_client.alogout()
        md = await self.async_client.get("/agents.md")
        self.assertEqual(md["Content-Type"], "text/markdown; charset=utf-8")
        self.assertContains(md, "http://testserver/api/v1/auth/redeem")
        self.assertContains(md, "Authorization: Bearer")
        self.assertContains(md, "http://testserver/api/v1/docs")

    async def test_permissions_expiry_and_revoking(self):
        await self.async_client.aforce_login(self.member_user)
        self.assertEqual((await self.async_client.get(self.url("invite"), **HTMX)).status_code, 403)
        self.assertEqual((await self.async_client.post(self.url("invite_details", kind="human"), {"name": "X"}, **HTMX)).status_code, 403)
        self.assertFalse(await Invite.objects.aexists())

        await self.invite("human", "Old")
        await Invite.objects.aupdate(expires_at=timezone.now() - timedelta(minutes=1))
        old = await Invite.objects.aget()
        await self.async_client.alogout()
        self.assertEqual((await self.async_client.get(old.get_absolute_url())).status_code, 410)

        await self.invite("agent", "Bot")
        bot = await Invite.objects.aget(name="Bot")
        members = await self.async_client.get(self.url("members"), **HTMX)
        self.assertContains(members, "Pending invites")
        self.assertContains(members, "Bot")
        self.assertNotContains(members, "Old")  # Expired.
        revoked = await self.async_client.post(self.url("invite_revoke", invite_id=bot.pk), **HTMX)
        self.assertNotContains(revoked, "Bot")
        await bot.arefresh_from_db()
        self.assertIsNotNone(bot.revoked_at)
