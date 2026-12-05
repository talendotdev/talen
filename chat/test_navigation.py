"""Moving between workspace pages without a page load (tether.navigation, chat.live.pages)."""

import asyncio

from chat.live import Event, OpenPages, hub
from chat.live import pages as live_pages
from chat.models import Conversation, Message, TaskList
from chat.tests import ChatTestCase
from tether.navigation import TARGET

BOOSTED = {"HX-Request": "true", "HX-Boosted": "true"}
RESTORE = {"HX-Request": "true", "HX-History-Restore-Request": "true"}


class NavigationTests(ChatTestCase):
    def setUp(self):
        self.async_client.force_login(self.alice)

    def assertView(self, response):
        """The contents of #workspace-view, with the title, and nothing that lives outside it."""
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertTrue(html.lstrip().startswith("<title>"), html[:200])
        self.assertIn('id="sidebar-nav"', html)
        self.assertIn('id="thread-pane"', html)
        for outside in ("<html", "<head>", 'id="workspace-view"', 'id="modal-root"', "data-live-url", 'id="nav-toggle"'):
            self.assertNotIn(outside, html)
        self.assertEqual(response["HX-Retarget"], TARGET)
        self.assertEqual(response["HX-Reswap"], "innerHTML")
        self.assertIn("HX-Boosted", response["Vary"])
        return html

    async def test_full_page_load_has_the_whole_shell(self):
        response = await self.async_client.get(self.url("conversation", self.general))
        html = response.content.decode()
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn('id="workspace-view" hx-history-elt', html)
        self.assertIn('hx-boost="true"', html)
        self.assertIn("data-live-url", html)
        self.assertFalse(response.has_header("HX-Retarget"))

    async def test_boosted_conversation_renders_only_the_view(self):
        path = self.url("conversation", self.side)
        html = self.assertView(await self.async_client.get(path, headers=BOOSTED))
        self.assertIn("<title>#side · Acme</title>", html)
        self.assertIn('id="messages"', html)
        self.assertIn(f'data-open-conversation="{self.side.public_id}"', html)
        self.assertIn('aria-current="page"', html)  # The sidebar marks the new conversation.
        response = await self.async_client.get(path + "?message=x", headers=BOOSTED)
        self.assertEqual(response["HX-Push-Url"], path + "?message=x")

    async def test_boosted_thread_gets_the_page_not_the_pane(self):
        parent = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="parent")
        await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="a reply", parent=parent)
        path = f"{self.url('conversation', self.general)}p{parent.ts.replace('.', '')}/thread/"
        # A plain htmx request (the Reply button) still gets just the pane.
        pane = (await self.async_client.get(path, headers={"HX-Request": "true"})).content.decode()
        self.assertIn(f'id="thread-replies-{parent.pk}"', pane)
        self.assertNotIn('id="sidebar-nav"', pane)
        # A navigation (a link to the thread, or Back to it) gets the conversation with it open.
        for headers in (BOOSTED, RESTORE):
            response = await self.async_client.get(path, headers=headers)
            html = self.assertView(response)
            self.assertIn(f'id="thread-replies-{parent.pk}"', html)
            self.assertIn('id="messages"', html)
        self.assertFalse(response.has_header("HX-Push-Url"))  # Back doesn't push.

    async def test_boosted_list_ignores_its_fragment_target(self):
        task_list = await TaskList.objects.acreate(workspace=self.workspace, title="Chores", created_by=self.alice_member, updated_by=self.alice_member)
        path = task_list.get_absolute_url()
        fragment = await self.async_client.get(path, headers={"HX-Request": "true", "HX-Target": "tasks"})
        self.assertNotIn('id="sidebar-nav"', fragment.content.decode())
        html = self.assertView(await self.async_client.get(path, headers={**BOOSTED, "HX-Target": "tasks"}))
        self.assertIn("data-task-list", html)

    async def test_redirects_pass_through(self):
        response = await self.async_client.get(self.url("workspace_home"), headers=BOOSTED)
        self.assertEqual(response.status_code, 302)
        await self.async_client.aforce_login(self.bob)  # Joining #side: a boosted form.
        response = await self.async_client.post(self.url("join", self.side), headers=BOOSTED)
        self.assertRedirects(response, self.url("conversation", self.side), fetch_redirect_response=False)

    async def test_what_isnt_a_page_loads_in_full(self):
        # JSON, an error, anything the shell didn't render: htmx is told to load it as a page.
        for path in (self.url("mention_candidates"), self.url("channel_candidates")):
            response = await self.async_client.get(path, headers=BOOSTED)
            self.assertEqual(response["HX-Redirect"], path)
            self.assertEqual(response.content, b"")

    async def test_navigation_still_enforces_access(self):
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        await Message.objects.acreate(conversation=secret, author=self.bob_member, body="hush")
        await self.async_client.aforce_login(self.bob)  # Not a member of it, and not an admin.
        path = self.url("conversation", secret)
        for headers in (BOOSTED, RESTORE):
            response = await self.async_client.get(path, headers=headers)
            self.assertEqual(response["HX-Redirect"], path)  # A full load, which is a 404.
            self.assertNotIn(b"hush", response.content)
        self.assertEqual((await self.async_client.get(path)).status_code, 404)

    async def test_other_htmx_requests_are_unchanged(self):
        response = await self.async_client.get(self.url("switcher"), headers={"HX-Request": "true"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.has_header("HX-Retarget"))


class OpenPagesTests(ChatTestCase):
    def test_a_page_moves_only_while_connected(self):
        pages = OpenPages()
        pages.navigate(1, "page", 5)
        self.assertEqual(pages.open(1, "page", default=None), None)
        with pages.connect(1, "page", 3):
            self.assertEqual(pages.open(1, "page"), 3)
            pages.navigate(2, "page", 9)  # Someone else's member id: not this page.
            pages.navigate(1, "page", 4)
            self.assertEqual(pages.open(1, "page"), 4)
            with pages.connect(1, "page", 7):  # A reconnect overlapping the old stream.
                self.assertEqual(pages.open(1, "page"), 7)
            self.assertEqual(pages.open(1, "page"), 7)
        self.assertEqual(pages.open(1, "page", default=None), None)


class LiveAfterNavigationTests(ChatTestCase):
    """The stream a page opened keeps working, for the new conversation, after it navigates."""

    async def next_event(self, stream) -> str:
        return (await asyncio.wait_for(anext(stream), timeout=2)).decode()

    async def test_stream_follows_the_page(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("events"), {"open": self.general.public_id, "client": "page-1"})
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")

        # The page moves to #side, with its client id, and keeps the stream.
        page = await self.async_client.get(self.url("conversation", self.side), headers={**BOOSTED, "X-Tether-Client": "page-1"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(live_pages.open(self.alice_member.pk, "page-1"), self.side.pk)

        here = await Message.objects.acreate(conversation=self.side, author=self.bob_member, body="in side")
        hub.publish(self.workspace.pk, Event("message.created", self.side.pk, here.pk))
        chunk = await self.next_event(stream)
        self.assertIn('hx-swap-oob="beforeend:#messages"', chunk)
        self.assertIn("in side", chunk)

        # #general is now somewhere else: its sidebar entry turns unread, nothing is appended.
        there = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="in general")
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, there.pk))
        chunk = await self.next_event(stream)
        self.assertIn(f'id="sidebar-{self.general.public_id}"', chunk)
        self.assertNotIn("beforeend:#messages", chunk)
        self.assertNotIn("in general", chunk)
