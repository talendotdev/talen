from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from chat.models import GENERAL_CHANNEL, Conversation
from tether.panes import panes
from workspaces.services import create_workspace


class PaneWidthTests(SimpleTestCase):
    def style(self, **cookies) -> str:
        request = RequestFactory().get("/")
        request.COOKIES.update(cookies)
        return panes(request)["pane_style"]

    def test_saved_widths_become_css_variables(self):
        self.assertEqual(self.style(pane_sidebar="300", pane_thread="500"), "--sidebar-w: 300px; --thread-w: 500px")

    def test_nothing_saved_keeps_the_defaults(self):
        self.assertEqual(self.style(), "")

    def test_bad_or_out_of_range_values_are_ignored(self):
        # The cookie goes into a style attribute, so only plain numbers within the limits get through.
        for value in ["abc", "300px", "-5", "1e3", "10", "5000", "300; color: red", ""]:
            with self.subTest(value=value):
                self.assertEqual(self.style(pane_sidebar=value), "")


class PaneResizerRenderTests(TestCase):
    async def test_shell_renders_handles_and_saved_widths(self):
        alice = await User.objects.acreate_user("alice")
        workspace = await sync_to_async(create_workspace)(user=alice, name="Acme")
        general = await Conversation.objects.aget(workspace=workspace, name=GENERAL_CHANNEL)
        await self.async_client.aforce_login(alice)
        self.async_client.cookies["pane_sidebar"] = "320"
        url = reverse("chat:conversation", kwargs={"slug": workspace.slug, "conversation_id": general.public_id})
        response = await self.async_client.get(url)
        self.assertContains(response, 'style="--sidebar-w: 320px"')
        self.assertContains(response, 'data-resize="sidebar"')
        self.assertContains(response, 'data-resize="thread"')
