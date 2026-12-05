from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from chat.display import decorate
from chat.models import GENERAL_CHANNEL, Activity, Conversation, ConversationMember, Message, Reaction, SidebarSection
from chat.live import Event, hub, sse_message
from chat.services import get_or_create_dm
from chat.views import PAGE_SIZE
from tether.middleware import activate_timezone
from workspaces.models import Member
from workspaces.services import create_workspace

User = get_user_model()
# AsyncClient takes request headers through `headers=`, not HTTP_* keyword arguments.
HTMX = {"headers": {"HX-Request": "true"}}


class ChatTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", first_name="Alice")
        cls.bob = User.objects.create_user("bob", first_name="Bob")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.alice_member = cls.workspace.members.get(user=cls.alice)
        cls.bob_member = Member.objects.create(
            workspace=cls.workspace, kind=Member.Kind.HUMAN, user=cls.bob, display_name="Bob"
        )
        cls.general = Conversation.objects.get(workspace=cls.workspace, name=GENERAL_CHANNEL)
        cls.side = Conversation.objects.create(workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="side")
        ConversationMember.objects.create(conversation=cls.side, member=cls.alice_member)

    def url(self, name: str, conversation: Conversation | None = None) -> str:
        kwargs = {"slug": self.workspace.slug}
        if conversation is not None:
            kwargs["conversation_id"] = conversation.public_id
        return reverse(f"chat:{name}", kwargs=kwargs)


class WorkspaceHomeTests(ChatTestCase):
    def test_new_workspace_has_general_with_owner(self):
        self.assertTrue(self.general.memberships.filter(member=self.alice_member).exists())

    async def test_opens_general_then_last_conversation(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("workspace_home"))
        self.assertRedirects(response, self.url("conversation", self.general), fetch_redirect_response=False)

        await self.async_client.get(self.url("conversation", self.side))
        response = await self.async_client.get(self.url("workspace_home"))
        self.assertRedirects(response, self.url("conversation", self.side), fetch_redirect_response=False)


class ConversationViewTests(ChatTestCase):
    async def test_shows_messages_and_sidebar(self):
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="Hello <b>world</b>")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(response, "This is the very beginning of the")
        self.assertContains(response, "Hello &lt;b&gt;world&lt;/b&gt;")
        self.assertContains(response, self.url("conversation", self.side))  # Sidebar lists joined channels.
        self.assertContains(response, "Message #general")

    async def test_outsiders_get_404(self):
        outsider = await User.objects.acreate(username="eve")
        await self.async_client.aforce_login(outsider)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertEqual(response.status_code, 404)

    async def test_dms_are_private_to_participants(self):
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.alice_member)
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(self.url("conversation", dm))).status_code, 404)

    async def test_non_member_can_read_and_join_channel(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("conversation", self.side))
        self.assertContains(response, "Join channel")
        self.assertNotContains(response, "data-composer")

        post = await self.async_client.post(self.url("messages", self.side), {"body": "hi"}, **HTMX)
        self.assertEqual(post.status_code, 403)

        await self.async_client.post(self.url("join", self.side))
        self.assertTrue(await self.side.memberships.filter(member=self.bob_member).aexists())
        post = await self.async_client.post(self.url("messages", self.side), {"body": "hi"}, **HTMX)
        self.assertEqual(post.status_code, 200)


class SendMessageTests(ChatTestCase):
    async def test_post_returns_rendered_message(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(
            self.url("messages", self.general), {"body": "  line one\nline <two>  "}, **HTMX
        )
        message = await Message.objects.select_related("author").aget(conversation=self.general)
        self.assertEqual((message.body, message.author), ("line one\nline <two>", self.alice_member))
        self.assertContains(response, f'id="message-{message.pk}"')
        self.assertContains(response, "<p>line one<br />\nline &lt;two&gt;</p>")  # Markdown, HTML escaped.
        self.assertNotContains(response, "<html")

    async def test_continuation_hides_header(self):
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="first")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("messages", self.general), {"body": "second"}, **HTMX)
        self.assertNotContains(response, "Alice")  # No author header on a continuation.

    async def test_blank_message_is_rejected(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("messages", self.general), {"body": "   "}, **HTMX)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(await Message.objects.aexists())


class HistoryTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.messages = Message.objects.bulk_create(
            Message(conversation=cls.general, author=cls.alice_member, body=f"message {i}")
            for i in range(PAGE_SIZE * 2 + 10)
        )
        Message.objects.create(
            conversation=cls.general, author=cls.bob_member, body="a thread reply", parent=cls.messages[-1]
        )

    def ids(self, response) -> list[int]:
        return [int(i) for i in __import__("re").findall(r'id="message-(\d+)"', response.content.decode())]

    async def test_pages_back_to_the_start(self):
        await self.async_client.aforce_login(self.alice)
        all_ids = [m.pk for m in self.messages]

        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertEqual(self.ids(response), all_ids[-PAGE_SIZE:])
        self.assertContains(response, f"?before={all_ids[-PAGE_SIZE]}")
        self.assertNotContains(response, "a thread reply")

        response = await self.async_client.get(
            self.url("messages", self.general), {"before": all_ids[-PAGE_SIZE]}, **HTMX
        )
        self.assertEqual(self.ids(response), all_ids[-2 * PAGE_SIZE : -PAGE_SIZE])
        self.assertNotContains(response, "This is the very beginning of the")

        response = await self.async_client.get(
            self.url("messages", self.general), {"before": all_ids[-2 * PAGE_SIZE]}, **HTMX
        )
        self.assertEqual(self.ids(response), all_ids[:10])
        self.assertContains(response, "This is the very beginning of the")
        self.assertNotContains(response, "?before=")

    async def test_before_must_be_an_id(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("messages", self.general), {"before": "x"}, **HTMX)
        self.assertEqual(response.status_code, 400)


class CreateChannelTests(ChatTestCase):
    async def test_requires_htmx(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("channel_new"))
        self.assertRedirects(response, self.url("workspace_home"), fetch_redirect_response=False)

    async def test_opens_dialog(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("channel_new"), **HTMX)
        self.assertContains(response, "<dialog data-modal")

    async def test_creates_normalised_channel_and_joins_creator(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(
            self.url("channel_new"), {"name": "  #Release Planning ", "description": "Ship it"}, **HTMX
        )
        channel = await Conversation.objects.aget(workspace=self.workspace, name="release-planning")
        self.assertEqual(response["HX-Redirect"], self.url("conversation", channel))
        self.assertEqual(channel.description, "Ship it")
        self.assertTrue(await channel.memberships.filter(member=self.alice_member).aexists())

    async def test_errors_rerender_the_form_only(self):
        await self.async_client.aforce_login(self.alice)
        for name, error in [("side", "#side already exists."), ("-bad!", "Use lowercase letters")]:
            response = await self.async_client.post(self.url("channel_new"), {"name": name}, **HTMX)
            self.assertContains(response, error)
            self.assertNotContains(response, "<dialog")


class DecorateTests(SimpleTestCase):
    def message(self, author_id: int, at: datetime) -> Message:
        return Message(author_id=author_id, created_at=at, body="")

    def test_grouping_and_day_labels(self):
        start = timezone.now().replace(hour=12, minute=0) - timedelta(days=1)
        messages = decorate(
            [
                self.message(1, start),
                self.message(1, start + timedelta(minutes=4)),  # same author, within the window
                self.message(2, start + timedelta(minutes=5)),  # different author
                self.message(2, start + timedelta(minutes=11)),  # same author, outside the window
                self.message(2, start + timedelta(days=1, minutes=12)),  # next day
            ]
        )
        self.assertEqual([m.continues for m in messages], [False, True, False, False, False])
        self.assertEqual([m.day_label for m in messages], ["Yesterday", None, None, None, "Today"])

    def test_previous_message_carries_over(self):
        now = timezone.now()
        [message] = decorate([self.message(1, now)], previous=self.message(1, now - timedelta(minutes=1)))
        self.assertEqual((message.continues, message.day_label), (True, None))


class TimezoneMiddlewareTests(SimpleTestCase):
    def tearDown(self):
        timezone.deactivate()

    def test_cookie_sets_timezone(self):
        request = RequestFactory().get("/", HTTP_COOKIE="tz=Asia/Tokyo")
        activate_timezone(request)
        self.assertEqual(timezone.get_current_timezone(), ZoneInfo("Asia/Tokyo"))

    def test_bad_cookie_falls_back_to_utc(self):
        for value in ["../../etc/passwd", "Not/AZone", "America"]:
            activate_timezone(RequestFactory().get("/", HTTP_COOKIE=f"tz={value}"))
            self.assertEqual(timezone.get_current_timezone_name(), "UTC")


class PublicIdTests(ChatTestCase):
    def test_ids_are_slack_style(self):
        dm = get_or_create_dm(self.alice_member, self.bob_member)
        self.assertRegex(self.general.public_id, r"^C[0-9A-Z]{10}$")
        self.assertRegex(dm.public_id, r"^D[0-9A-Z]{10}$")
        self.assertEqual(self.url("conversation", self.general), f"/w/acme/{self.general.public_id}/")

    def test_id_is_kept_on_save(self):
        before = self.general.public_id
        self.general.topic = "changed"
        self.general.save()
        self.general.refresh_from_db()
        self.assertEqual(self.general.public_id, before)

    async def test_database_ids_and_unknown_ids_404(self):
        await self.async_client.aforce_login(self.alice)
        for path in [f"/w/acme/c/{self.general.pk}/", f"/w/acme/{self.general.pk}/", "/w/acme/C0000000000/"]:
            response = await self.async_client.get(path)
            self.assertEqual(response.status_code, 404, path)

    async def test_ids_from_another_workspace_404(self):
        other = await sync_to_async(create_workspace)(user=self.alice, name="Other")
        other_general = await Conversation.objects.aget(workspace=other, name=GENERAL_CHANNEL)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(f"/w/acme/{other_general.public_id}/")
        self.assertEqual(response.status_code, 404)


class EditDeleteTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.mine = Message.objects.create(conversation=cls.general, author=cls.alice_member, body="original")
        cls.theirs = Message.objects.create(conversation=cls.general, author=cls.bob_member, body="bob's")

    def message_url(self, name: str, message: Message) -> str:
        return reverse(
            f"chat:{name}",
            kwargs={"slug": self.workspace.slug, "conversation_id": self.general.public_id, "message_ts": message.ts},
        )

    async def test_edit_own_message(self):
        await self.async_client.aforce_login(self.alice)
        form = await self.async_client.get(self.message_url("message_edit", self.mine), **HTMX)
        self.assertContains(form, "data-edit")
        response = await self.async_client.post(self.message_url("message_edit", self.mine), {"body": "fixed"}, **HTMX)
        self.assertContains(response, "fixed")
        self.assertContains(response, "(edited)")
        await self.mine.arefresh_from_db()
        self.assertEqual(self.mine.body, "fixed")
        self.assertIsNotNone(self.mine.edited_at)

    async def test_unchanged_edit_is_not_marked_edited(self):
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.message_url("message_edit", self.mine), {"body": "original"}, **HTMX)
        await self.mine.arefresh_from_db()
        self.assertIsNone(self.mine.edited_at)

    async def test_members_cannot_edit_or_delete_others(self):
        await self.async_client.aforce_login(self.bob)  # A plain member.
        for name in ("message_edit", "message_delete"):
            response = await self.async_client.post(self.message_url(name, self.mine), {"body": "x"}, **HTMX)
            self.assertEqual(response.status_code, 403, name)
        self.assertTrue(await Message.objects.filter(pk=self.mine.pk, body="original").aexists())

    async def test_admins_delete_but_cannot_edit_others(self):
        await self.async_client.aforce_login(self.alice)  # The workspace owner.
        edit = await self.async_client.post(self.message_url("message_edit", self.theirs), {"body": "x"}, **HTMX)
        self.assertEqual(edit.status_code, 403)
        delete = await self.async_client.post(self.message_url("message_delete", self.theirs), **HTMX)
        self.assertEqual(delete.status_code, 200)
        self.assertFalse(await Message.objects.filter(pk=self.theirs.pk).aexists())

    async def test_actions_follow_permissions(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(response, self.message_url("message_edit", self.theirs))
        self.assertNotContains(response, self.message_url("message_edit", self.mine))
        self.assertNotContains(response, self.message_url("message_delete", self.mine))

        await self.async_client.aforce_login(self.alice)  # Owner: deletes anything, edits only her own.
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(response, self.message_url("message_delete", self.theirs))
        self.assertNotContains(response, self.message_url("message_edit", self.theirs))

    async def test_delete_removes_message(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.message_url("message_delete", self.mine), **HTMX)
        self.assertEqual(response["HX-Reswap"], "delete")
        self.assertFalse(await Message.objects.filter(pk=self.mine.pk).aexists())

    async def test_delete_with_replies_leaves_placeholder(self):
        await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="reply", parent=self.mine)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.message_url("message_delete", self.mine), **HTMX)
        self.assertContains(response, "This message was deleted.")
        await self.mine.arefresh_from_db()
        self.assertEqual(self.mine.body, "")
        self.assertIsNotNone(self.mine.deleted_at)
        self.assertEqual(await self.mine.replies.acount(), 1)


class ChannelMembershipTests(ChatTestCase):
    async def test_leave_channel(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("leave", self.side))
        self.assertRedirects(response, self.url("conversation", self.general), fetch_redirect_response=False)
        self.assertFalse(await self.side.memberships.filter(member=self.alice_member).aexists())

    async def test_cannot_leave_general(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("leave", self.general))
        self.assertEqual(response.status_code, 403)

    async def test_browse_lists_all_channels(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("channel_browse"), **HTMX)
        self.assertContains(response, self.url("conversation", self.side))
        self.assertContains(response, self.url("join", self.side))  # Bob isn't in #side.


class UnreadTests(ChatTestCase):
    async def sidebar(self, user) -> str:
        await self.async_client.aforce_login(user)
        response = await self.async_client.get(self.url("conversation", self.general))
        return response.content.decode()

    def side_item(self, html: str) -> str:
        start = html.index(f'id="sidebar-{self.side.public_id}"')
        return html[start : start + 600]

    async def test_unread_until_opened(self):
        await Message.objects.acreate(conversation=self.side, author=self.bob_member, body="ping")
        self.assertIn("font-black", self.side_item(await self.sidebar(self.alice)))
        await self.async_client.get(self.url("conversation", self.side))
        self.assertNotIn("font-black", self.side_item(await self.sidebar(self.alice)))

    async def test_own_messages_and_thread_replies_dont_count(self):
        top = await Message.objects.acreate(conversation=self.side, author=self.alice_member, body="mine")
        await self.async_client.aforce_login(self.alice)
        await self.async_client.get(self.url("conversation", self.side))
        await Message.objects.acreate(conversation=self.side, author=self.bob_member, body="reply", parent=top)
        self.assertNotIn("font-black", self.side_item(await self.sidebar(self.alice)))


class CatchUpTests(ChatTestCase):
    async def test_after_returns_newer_messages_only(self):
        old = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="old")
        new = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="new")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("messages", self.general), {"after": old.pk}, **HTMX)
        self.assertContains(response, f'id="message-{new.pk}"')
        self.assertNotContains(response, f'id="message-{old.pk}"')


class LiveEventTests(ChatTestCase):
    """Drive events_view directly: read its stream, publish to the hub, read what each viewer gets."""

    async def open_stream(self, user, conversation, client="page-1"):
        await self.async_client.aforce_login(user)
        response = await self.async_client.get(
            self.url("events"), {"open": conversation.public_id, "client": client}
        )
        self.assertEqual(response["Content-Type"], "text/event-stream")
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")
        return stream

    async def next_event(self, stream) -> str:
        import asyncio

        return (await asyncio.wait_for(anext(stream), timeout=2)).decode()

    async def test_new_message_in_open_conversation_is_appended(self):
        stream = await self.open_stream(self.alice, self.general)
        message = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="live!")
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, message.pk, origin="other-page"))
        chunk = await self.next_event(stream)
        self.assertTrue(chunk.startswith("event: oob\n"))
        self.assertIn('hx-swap-oob="beforeend:#messages"', chunk)
        self.assertIn("live!", chunk)

    async def test_message_elsewhere_marks_sidebar_unread(self):
        stream = await self.open_stream(self.alice, self.general)
        message = await Message.objects.acreate(conversation=self.side, author=self.bob_member, body="psst")
        hub.publish(self.workspace.pk, Event("message.created", self.side.pk, message.pk))
        chunk = await self.next_event(stream)
        self.assertIn(f'id="sidebar-{self.side.public_id}"', chunk)
        self.assertIn("font-black", chunk)
        self.assertNotIn("psst", chunk)

    async def test_origin_page_and_private_dms_get_nothing(self):
        stream = await self.open_stream(self.bob, self.general, client="bobs-page")
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.alice_member)
        secret = await Message.objects.acreate(conversation=dm, author=self.alice_member, body="secret")
        own = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="own")
        hub.publish(self.workspace.pk, Event("message.created", dm.pk, secret.pk))
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, own.pk, origin="bobs-page"))
        # Neither produces output, so the next thing on the stream is this marker event.
        marker = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="marker")
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, marker.pk))
        chunk = await self.next_event(stream)
        self.assertIn("marker", chunk)
        self.assertNotIn("secret", chunk)

    async def test_delete_event_removes_message(self):
        stream = await self.open_stream(self.alice, self.general)
        hub.publish(self.workspace.pk, Event("message.deleted", self.general.pk, 12345))
        self.assertIn('id="message-12345" hx-swap-oob="delete"', await self.next_event(stream))

    def test_sse_message_format(self):
        self.assertEqual(sse_message("oob", "<a>\n<b>"), "event: oob\ndata: <a>\ndata: <b>\n\n")


class TypingTests(ChatTestCase):
    """Typing pings (chat.services.typing): who may send them, and whose live stream shows them."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        ConversationMember.objects.create(conversation=cls.general, member=cls.bob_member)
        cls.carol = User.objects.create_user("carol")
        cls.carol_member = Member.objects.create(workspace=cls.workspace, kind=Member.Kind.HUMAN, user=cls.carol, display_name="Carol")
        ConversationMember.objects.create(conversation=cls.general, member=cls.carol_member)

    def setUp(self):
        from chat.services import typing

        typing.reset()

    async def client_for(self, user):
        from django.test import AsyncClient

        client = AsyncClient()
        await client.aforce_login(user)
        return client

    async def ping(self, user, conversation, **data):
        client = await self.client_for(user)
        return await client.post(self.url("typing", conversation), data, headers={"X-Tether-Client": f"{user.username}-page"})

    async def open_stream(self, user, conversation):
        client = await self.client_for(user)
        response = await client.get(self.url("events"), {"open": conversation.public_id, "client": f"{user.username}-page"})
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")
        return stream

    async def next_event(self, stream) -> str:
        import asyncio

        return (await asyncio.wait_for(anext(stream), timeout=2)).decode()

    def typing_data(self, chunk: str) -> dict:
        import json

        self.assertTrue(chunk.startswith("event: typing\n"), chunk)
        return json.loads(chunk.split("data: ", 1)[1])

    async def marker(self, conversation, author):
        """A message from someone else in another channel: it re-renders the sidebar, so it shows on every stream."""
        message = await Message.objects.acreate(conversation=conversation, author=author, body="marker")
        hub.publish(self.workspace.pk, Event("message.created", conversation.pk, message.pk))

    async def test_members_of_the_conversation_may_ping(self):
        response = await self.ping(self.alice, self.general)
        self.assertEqual(response.status_code, 204)
        self.assertEqual((await self.ping(self.alice, self.general, stop="1")).status_code, 204)

    async def test_refusals(self):
        # Bob can read #side (public) but isn't in it.
        self.assertEqual((await self.ping(self.bob, self.side)).status_code, 403)
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.carol_member)
        self.assertEqual((await self.ping(self.bob, dm)).status_code, 404)  # Someone else's DM.
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        self.assertEqual((await self.ping(self.bob, secret)).status_code, 404)
        old = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="old", archived_at=timezone.now())
        await ConversationMember.objects.acreate(conversation=old, member=self.alice_member)
        self.assertEqual((await self.ping(self.alice, old)).status_code, 403)
        client = await self.client_for(self.alice)
        self.assertEqual((await client.get(self.url("typing", self.general))).status_code, 405)

    async def test_thread_must_be_a_top_level_message_here(self):
        parent = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="parent")
        reply = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="reply", parent=parent)
        elsewhere = await Message.objects.acreate(conversation=self.side, author=self.alice_member, body="side")
        self.assertEqual((await self.ping(self.alice, self.general, thread=parent.ts)).status_code, 204)
        self.assertEqual((await self.ping(self.alice, self.general, thread=reply.ts)).status_code, 404)
        self.assertEqual((await self.ping(self.alice, self.general, thread=elsewhere.ts)).status_code, 404)

    async def test_readers_see_it_but_not_the_typist(self):
        bob = await self.open_stream(self.bob, self.general)
        alice = await self.open_stream(self.alice, self.general)
        await self.ping(self.alice, self.general)
        data = self.typing_data(await self.next_event(bob))
        self.assertEqual(data["member"], {"id": self.alice_member.pk, "name": self.alice_member.display_name, "kind": "human"})
        self.assertEqual((data["conversation"], data["thread_ts"], data["typing"], data["seconds"]), (self.general.public_id, None, True, 6))
        # Alice's own stream skips it: the next thing she gets is the marker.
        await self.marker(self.side, self.bob_member)
        self.assertIn("event: oob", await self.next_event(alice))

    async def test_outsiders_and_other_conversations_get_nothing(self):
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        carol_on_dm = await self.open_stream(self.carol, dm)  # Not hers: the stream has nothing open.
        carol_on_general = await self.open_stream(self.carol, self.general)
        await self.ping(self.alice, dm)
        await ConversationMember.objects.acreate(conversation=self.side, member=self.carol_member)
        await self.marker(self.side, self.alice_member)
        self.assertIn("event: oob", await self.next_event(carol_on_dm))
        self.assertIn("event: oob", await self.next_event(carol_on_general))  # A DM ping isn't for #general.

    async def test_removed_from_a_private_channel_stops_seeing_it(self):
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        for member in (self.alice_member, self.carol_member):
            await ConversationMember.objects.acreate(conversation=secret, member=member)
        stream = await self.open_stream(self.carol, secret)
        await self.ping(self.alice, secret)
        self.assertTrue(self.typing_data(await self.next_event(stream))["typing"])
        await ConversationMember.objects.filter(conversation=secret, member=self.carol_member).adelete()
        await self.ping(self.alice, secret, stop="1")
        await self.marker(self.general, self.bob_member)
        self.assertIn("event: oob", await self.next_event(stream))

    async def test_thread_pings_carry_the_thread(self):
        parent = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="parent")
        stream = await self.open_stream(self.bob, self.general)
        await self.ping(self.alice, self.general, thread=parent.ts)
        self.assertEqual(self.typing_data(await self.next_event(stream))["thread_ts"], parent.ts)
        await self.ping(self.alice, self.general)  # The main composer is a separate place: announced too.
        self.assertIsNone(self.typing_data(await self.next_event(stream))["thread_ts"])

    async def test_sending_clears_it(self):
        stream = await self.open_stream(self.bob, self.general)
        await self.ping(self.alice, self.general)
        self.assertTrue(self.typing_data(await self.next_event(stream))["typing"])
        client = await self.client_for(self.alice)
        response = await client.post(self.url("messages", self.general), {"body": "done"}, headers={"HX-Request": "true", "X-Tether-Client": "alice-page"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("done", await self.next_event(stream))  # The message first,
        stopped = self.typing_data(await self.next_event(stream))  # then the indicator goes.
        self.assertEqual((stopped["typing"], stopped["member"]["id"]), (False, self.alice_member.pk))

    async def test_a_reply_clears_only_the_thread(self):
        parent = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="parent")
        stream = await self.open_stream(self.bob, self.general)
        await self.ping(self.alice, self.general)
        await self.ping(self.alice, self.general, thread=parent.ts)
        await self.next_event(stream)
        await self.next_event(stream)
        client = await self.client_for(self.alice)
        url = reverse("chat:reply", kwargs={"slug": self.workspace.slug, "conversation_id": self.general.public_id, "message_ts": parent.ts})
        await client.post(url, {"body": "in thread"}, headers={"HX-Request": "true", "X-Tether-Client": "alice-page"})
        chunk = await self.next_event(stream)
        while not chunk.startswith("event: typing"):
            chunk = await self.next_event(stream)
        stopped = self.typing_data(chunk)
        self.assertEqual((stopped["typing"], stopped["thread_ts"]), (False, parent.ts))
        from chat.services import typing

        self.assertTrue(typing.is_typing(self.alice_member, self.general))  # Still writing in the main composer.

    async def test_a_stop_without_a_start_announces_nothing(self):
        stream = await self.open_stream(self.bob, self.general)
        await self.ping(self.alice, self.general, stop="1")
        await self.marker(self.side, self.alice_member)
        await ConversationMember.objects.acreate(conversation=self.side, member=self.bob_member)
        await self.marker(self.side, self.alice_member)
        self.assertIn("event: oob", await self.next_event(stream))

    async def test_editing_and_tasks_have_no_typing_url(self):
        message = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="mine")
        client = await self.client_for(self.alice)
        page = await client.get(self.url("conversation", self.general))
        self.assertContains(page, f'data-typing-url="{self.url("typing", self.general)}"', count=1)
        self.assertContains(page, f'data-typing-indicator data-conversation="{self.general.public_id}" data-thread=""')
        edit = reverse("chat:message_edit", kwargs={"slug": self.workspace.slug, "conversation_id": self.general.public_id, "message_ts": message.ts})
        self.assertNotContains(await client.get(edit, headers={"HX-Request": "true"}), "data-typing-url")
        thread = reverse("chat:thread", kwargs={"slug": self.workspace.slug, "conversation_id": self.general.public_id, "message_ts": message.ts})
        pane = await client.get(thread, headers={"HX-Request": "true"})
        self.assertContains(pane, f'data-typing-thread="{message.ts}"')
        self.assertContains(pane, f'data-conversation="{self.general.public_id}" data-thread="{message.ts}"')


class DMTests(ChatTestCase):
    def test_one_dm_per_pair_in_either_order(self):
        first = get_or_create_dm(self.alice_member, self.bob_member)
        second = get_or_create_dm(self.bob_member, self.alice_member)
        self.assertEqual(first.pk, second.pk)
        self.assertRegex(first.public_id, r"^D")
        self.assertEqual(set(first.memberships.values_list("member", flat=True)), {self.alice_member.pk, self.bob_member.pk})

    def test_dm_with_yourself_has_one_member(self):
        dm = get_or_create_dm(self.alice_member, self.alice_member)
        self.assertEqual(dm.memberships.count(), 1)
        self.assertEqual(dm.dm_partner_id(self.alice_member), self.alice_member.pk)

    def test_members_must_share_a_workspace(self):
        other = create_workspace(user=self.bob, name="Elsewhere").members.get()
        with self.assertRaises(ValueError):
            get_or_create_dm(self.alice_member, other)

    async def test_start_dm_redirects_to_it(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("dm_start"), {"member": self.bob_member.pk})
        dm = await Conversation.objects.select_related("workspace").aget(kind=Conversation.Kind.DM)
        self.assertRedirects(response, dm.get_absolute_url(), fetch_redirect_response=False)
        again = await self.async_client.post(self.url("dm_start"), {"member": self.bob_member.pk})
        self.assertEqual(again["Location"], response["Location"])

    async def test_start_dm_rejects_unknown_members(self):
        outsider = await sync_to_async(create_workspace)(user=self.bob, name="Elsewhere")
        outsider_member = await outsider.members.aget()
        await self.async_client.aforce_login(self.alice)
        for value in ["", "abc", outsider_member.pk]:
            response = await self.async_client.post(self.url("dm_start"), {"member": value})
            self.assertEqual(response.status_code, 400, value)

    async def test_member_picker_lists_humans_and_agents(self):
        await Member.objects.acreate(workspace=self.workspace, kind=Member.Kind.AGENT, display_name="Scout")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("member_picker"), **HTMX)
        for text in ("Bob", "Scout", "Agent", "(you)"):
            self.assertContains(response, text)

    async def test_dm_page_and_sidebar(self):
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        await Message.objects.acreate(conversation=dm, author=self.bob_member, body="hey alice")
        await self.async_client.aforce_login(self.alice)

        general = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(general, self.url("conversation", dm))  # Listed in the sidebar.

        response = await self.async_client.get(self.url("conversation", dm))
        self.assertContains(response, "<title>Bob · Acme</title>", html=False)
        self.assertContains(response, "Message Bob")
        self.assertContains(response, "This conversation is just between")
        self.assertNotContains(response, "Join channel")
        self.assertNotContains(response, "Leave #")

    async def test_third_parties_cannot_open_a_dm(self):
        carol = await User.objects.acreate(username="carol")
        await Member.objects.acreate(workspace=self.workspace, kind=Member.Kind.HUMAN, user=carol, display_name="Carol")
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        await self.async_client.aforce_login(carol)
        for name in ("conversation", "messages"):
            response = await self.async_client.get(self.url(name, dm), {"before": 1})
            self.assertEqual(response.status_code, 404, name)

    async def test_new_dm_appears_in_recipients_sidebar_live(self):
        stream = await LiveEventTests.open_stream(self, self.bob, self.general)
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        message = await Message.objects.acreate(conversation=dm, author=self.alice_member, body="private hello")
        hub.publish(self.workspace.pk, Event("message.created", dm.pk, message.pk))
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertIn('id="sidebar-nav"', chunk)
        self.assertIn(self.url("conversation", dm), chunk)
        self.assertIn("font-black", chunk)  # Unread.
        self.assertIn('id="dm-panel-list"', chunk)  # The DMs tab's list, with Bob's own preview.
        self.assertIn("private hello", chunk)


class ThreadTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.parent = Message.objects.create(conversation=cls.general, author=cls.bob_member, body="question?")

    def message_url(self, name: str, message: Message, conversation: Conversation | None = None) -> str:
        conversation = conversation or self.general
        return reverse(
            f"chat:{name}",
            kwargs={"slug": self.workspace.slug, "conversation_id": conversation.public_id, "message_ts": message.ts},
        )

    async def reply(self, body="answer", parent=None):
        return await self.async_client.post(self.message_url("reply", parent or self.parent), {"body": body}, **HTMX)

    async def test_reply_returns_reply_and_updated_summary(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.reply()
        reply = await Message.objects.aget(parent=self.parent)
        self.assertContains(response, f'id="message-{reply.pk}"')
        self.assertContains(response, f'id="thread-summary-{self.parent.pk}" hx-swap-oob="true"')
        self.assertContains(response, "1 reply")
        self.assertNotContains(response, "Reply in thread")  # Replies can't be threaded further.

    async def test_threads_are_one_level_deep(self):
        reply = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="r", parent=self.parent)
        await self.async_client.aforce_login(self.alice)
        self.assertEqual((await self.reply(parent=reply)).status_code, 404)
        self.assertEqual((await self.async_client.get(self.message_url("thread", reply), **HTMX)).status_code, 404)

    async def test_cannot_reply_to_deleted_or_unjoined(self):
        await self.async_client.aforce_login(self.bob)
        side_parent = await Message.objects.acreate(conversation=self.side, author=self.alice_member, body="x")
        response = await self.async_client.post(self.message_url("reply", side_parent, self.side), {"body": "hi"}, **HTMX)
        self.assertEqual(response.status_code, 403)
        self.parent.deleted_at = timezone.now()
        await self.parent.asave()
        self.assertEqual((await self.reply()).status_code, 403)

    async def test_thread_pane_and_direct_link(self):
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="first reply", parent=self.parent)
        await self.async_client.aforce_login(self.alice)
        pane = await self.async_client.get(self.message_url("thread", self.parent), **HTMX)
        self.assertContains(pane, "first reply")
        self.assertContains(pane, f'id="thread-parent-{self.parent.pk}"')
        self.assertNotContains(pane, "<html")

        page = await self.async_client.get(self.message_url("thread", self.parent))
        self.assertContains(page, "<html")
        self.assertContains(page, "first reply")
        self.assertContains(page, "Message #general")  # The conversation is rendered behind it.

    async def test_main_list_shows_summary_not_replies(self):
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="hidden reply", parent=self.parent)
        await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="hidden reply 2", parent=self.parent)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertNotContains(response, "hidden reply")
        self.assertContains(response, "2 replies")
        self.assertContains(response, 'title="Bob"')  # Repliers' avatars.
        self.assertContains(response, 'title="Alice"')

    async def test_deleting_a_reply_updates_the_summary(self):
        reply = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="oops", parent=self.parent)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.message_url("message_delete", reply), **HTMX)
        self.assertFalse(await Message.objects.filter(pk=reply.pk).aexists())
        self.assertContains(response, f'id="thread-summary-{self.parent.pk}" hx-swap-oob="true"')
        self.assertNotContains(response, "1 reply")

    async def test_edit_reply(self):
        reply = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="typo", parent=self.parent)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.message_url("message_edit", reply), {"body": "fixed"}, **HTMX)
        self.assertContains(response, "fixed")
        self.assertNotContains(response, "Reply in thread")

    async def test_live_reply_updates_open_conversation_only(self):
        stream = await LiveEventTests.open_stream(self, self.alice, self.general)
        reply = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="live reply", parent=self.parent)
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, reply.pk, parent_id=self.parent.pk))
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertIn(f'hx-swap-oob="beforeend:#thread-replies-{self.parent.pk}"', chunk)
        self.assertIn("live reply", chunk)
        self.assertIn(f'id="thread-summary-{self.parent.pk}"', chunk)

        other = await LiveEventTests.open_stream(self, self.alice, self.side, client="page-2")
        reply2 = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="unseen", parent=self.parent)
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, reply2.pk, parent_id=self.parent.pk))
        marker = await Message.objects.acreate(conversation=self.side, author=self.bob_member, body="marker")
        hub.publish(self.workspace.pk, Event("message.created", self.side.pk, marker.pk))
        chunk = await LiveEventTests.next_event(self, other)
        self.assertIn("marker", chunk)  # The reply in #general produced nothing, and no unread marker.


class ReactionTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.message = Message.objects.create(conversation=cls.general, author=cls.bob_member, body="ship it?")
        cls.agent = Member.objects.create(workspace=cls.workspace, kind=Member.Kind.AGENT, display_name="Scout")

    def react_url(self, message=None, conversation=None) -> str:
        message, conversation = message or self.message, conversation or self.general
        return reverse(
            "chat:react",
            kwargs={"slug": self.workspace.slug, "conversation_id": conversation.public_id, "message_ts": message.ts},
        )

    async def test_toggle_on_and_off(self):
        await self.async_client.aforce_login(self.alice)
        on = await self.async_client.post(self.react_url(), {"emoji": "🚀"}, **HTMX)
        self.assertContains(on, f'id="reactions-{self.message.pk}"')
        self.assertContains(on, 'aria-pressed="true"')
        self.assertContains(on, "Alice reacted with 🚀")
        self.assertEqual(await Reaction.objects.acount(), 1)

        off = await self.async_client.post(self.react_url(), {"emoji": "🚀"}, **HTMX)
        self.assertNotContains(off, "🚀")
        self.assertEqual(await Reaction.objects.acount(), 0)

    async def test_groups_counts_and_agent_labels(self):
        await Reaction.objects.acreate(message=self.message, member=self.agent, emoji="👍")
        await Reaction.objects.acreate(message=self.message, member=self.bob_member, emoji="👍")
        await Reaction.objects.acreate(message=self.message, member=self.bob_member, emoji="🎉")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(response, "Scout (agent), Bob reacted with 👍")
        self.assertContains(response, "Bob reacted with 🎉")
        bar = response.content.decode().split(f'id="reactions-{self.message.pk}"')[1].split("</div>")[0]
        self.assertNotIn('aria-pressed="true"', bar)  # Alice reacted to neither.
        html = response.content.decode()
        self.assertLess(html.index("reacted with 👍"), html.index("reacted with 🎉"))  # Order of first use.

    async def test_rejects_unknown_emoji_deleted_messages_and_non_members(self):
        await self.async_client.aforce_login(self.alice)
        self.assertEqual((await self.async_client.post(self.react_url(), {"emoji": "x"}, **HTMX)).status_code, 400)
        self.assertEqual((await self.async_client.post(self.react_url(), {"emoji": "<b>"}, **HTMX)).status_code, 400)

        side_message = await Message.objects.acreate(conversation=self.side, author=self.alice_member, body="x")
        await self.async_client.aforce_login(self.bob)  # Not in #side.
        response = await self.async_client.post(self.react_url(side_message, self.side), {"emoji": "👍"}, **HTMX)
        self.assertEqual(response.status_code, 403)

        self.message.deleted_at = timezone.now()
        await self.message.asave()
        self.assertEqual((await self.async_client.post(self.react_url(), {"emoji": "👍"}, **HTMX)).status_code, 403)

    async def test_works_on_thread_replies(self):
        reply = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="r", parent=self.message)
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.react_url(reply), {"emoji": "👀"}, **HTMX)
        pane = await self.async_client.get(
            reverse("chat:thread", kwargs={"slug": "acme", "conversation_id": self.general.public_id, "message_ts": self.message.ts}),
            **HTMX,
        )
        self.assertContains(pane, f'id="reactions-{reply.pk}"')
        self.assertContains(pane, "Alice reacted with 👀")
        self.assertNotContains(pane, f'id="reactions-{self.message.pk}"')  # The read-only parent has no bar.

    async def test_live_reaction_update(self):
        stream = await LiveEventTests.open_stream(self, self.alice, self.general)
        await Reaction.objects.acreate(message=self.message, member=self.bob_member, emoji="🙏")
        hub.publish(self.workspace.pk, Event("reaction.changed", self.general.pk, self.message.pk))
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertIn(f'id="reactions-{self.message.pk}" hx-swap-oob="true"', chunk)
        self.assertIn("Bob reacted with 🙏", chunk)
        self.assertIn('aria-pressed="false"', chunk)  # Rendered for Alice, who didn't react.


class ChannelSettingsTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.bobs = Conversation.objects.create(
            workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="bobs", created_by=cls.bob_member
        )
        ConversationMember.objects.create(conversation=cls.bobs, member=cls.bob_member)

    def field_url(self, channel: Conversation, field: str) -> str:
        return reverse(
            "chat:channel_field", kwargs={"slug": "acme", "conversation_id": channel.public_id, "field": field}
        )

    async def test_creator_edits_fields_and_others_cannot(self):
        await self.async_client.aforce_login(self.bob)
        form = await self.async_client.get(self.field_url(self.bobs, "name"), **HTMX)
        self.assertContains(form, 'id="about-name"')
        self.assertContains(form, 'value="bobs"')
        response = await self.async_client.post(self.field_url(self.bobs, "name"), {"name": "Bob Stuff"}, **HTMX)
        await self.async_client.post(self.field_url(self.bobs, "topic"), {"topic": "t"}, **HTMX)
        await self.async_client.post(self.field_url(self.bobs, "description"), {"description": "All things Bob"}, **HTMX)
        await self.bobs.arefresh_from_db()
        self.assertEqual((self.bobs.name, self.bobs.topic, self.bobs.description), ("bob-stuff", "t", "All things Bob"))
        # The row comes back, with the header, modal title and sidebar entry updated out of band.
        self.assertContains(response, 'id="about-name"')
        self.assertContains(response, 'id="channel-title" hx-swap-oob="true"')
        self.assertContains(response, 'id="modal-title" hx-swap-oob="true"')
        self.assertContains(response, f'id="sidebar-{self.bobs.public_id}" hx-swap-oob="true"')
        self.assertEqual((await self.async_client.get(self.field_url(self.side, "topic"), **HTMX)).status_code, 403)
        self.assertEqual((await self.async_client.get(self.field_url(self.bobs, "nope"), **HTMX)).status_code, 404)

    async def test_general_keeps_its_name_but_topic_changes(self):
        await self.async_client.aforce_login(self.alice)
        refused = await self.async_client.post(self.field_url(self.general, "name"), {"name": "renamed"}, **HTMX)
        self.assertEqual(refused.status_code, 403)
        await self.async_client.post(self.field_url(self.general, "topic"), {"topic": "Hi"}, **HTMX)
        await self.general.arefresh_from_db()
        self.assertEqual((self.general.name, self.general.topic), ("general", "Hi"))
        self.assertEqual((await self.async_client.post(self.url("channel_archive", self.general))).status_code, 403)

    async def test_rename_to_taken_name(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(self.field_url(self.bobs, "name"), {"name": "side"}, **HTMX)
        self.assertContains(response, "#side already exists.")
        self.assertNotContains(response, "hx-swap-oob")

    async def test_details_tabs(self):
        await self.async_client.aforce_login(self.bob)
        modal = await self.async_client.get(self.url("channel_details", self.bobs), **HTMX)
        self.assertContains(modal, "<dialog data-modal")
        self.assertContains(modal, "Channel name")
        self.assertContains(modal, "Leave channel")
        self.assertContains(modal, "?tab=settings")  # Bob created it.
        tab = await self.async_client.get(
            self.url("channel_details", self.bobs) + "?tab=settings", headers={"HX-Request": "true", "HX-Target": "channel-details"}
        )
        self.assertNotContains(tab, "<dialog")
        self.assertContains(tab, "Change to a private channel")
        self.assertContains(tab, "Delete this channel")
        # Alice is a workspace owner, but a plain member of #general can't see its settings.
        side = await self.async_client.get(self.url("channel_details", self.general) + "?tab=settings", **HTMX)
        self.assertNotContains(side, "Change to a private channel")
        self.assertContains(side, "Channel name")  # Falls back to About.
        self.assertRedirects(
            await self.async_client.get(self.url("channel_details", self.bobs)),
            self.url("workspace_home"),
            fetch_redirect_response=False,
        )

    async def test_members_tab_add_and_remove(self):
        await self.async_client.aforce_login(self.bob)
        members = await self.async_client.get(self.url("channel_details", self.bobs) + "?tab=members", **HTMX)
        self.assertContains(members, "Members 1")
        self.assertContains(members, "Channel creator")
        adding = await self.async_client.get(self.url("channel_details", self.bobs) + "?tab=members&add=1", **HTMX)
        self.assertContains(adding, "Add people to #bobs")
        self.assertContains(adding, "Alice")
        await self.async_client.post(self.url("channel_add", self.bobs), {"member": self.alice_member.pk}, **HTMX)
        self.assertTrue(await self.bobs.memberships.filter(member=self.alice_member).aexists())

        response = await self.async_client.post(self.url("channel_remove", self.bobs), {"member": self.alice_member.pk}, **HTMX)
        self.assertContains(response, "Members 1")
        self.assertFalse(await self.bobs.memberships.filter(member=self.alice_member).aexists())
        yourself = await self.async_client.post(self.url("channel_remove", self.bobs), {"member": self.bob_member.pk}, **HTMX)
        self.assertEqual(yourself.status_code, 400)  # That's leaving.

        await ConversationMember.objects.acreate(conversation=self.side, member=self.bob_member)
        refused = await self.async_client.post(self.url("channel_remove", self.side), {"member": self.alice_member.pk}, **HTMX)
        self.assertEqual(refused.status_code, 403)  # Not Bob's channel.

    async def test_archived_channels_are_read_only_and_leave_the_sidebar(self):
        message = await Message.objects.acreate(conversation=self.bobs, author=self.bob_member, body="old news")
        await self.async_client.aforce_login(self.bob)
        await self.async_client.post(self.url("channel_archive", self.bobs))

        page = await self.async_client.get(self.url("conversation", self.bobs))
        self.assertContains(page, "It's read-only.")
        self.assertContains(page, "Unarchive channel")
        self.assertNotContains(page, "data-editor")
        self.assertNotContains(page, f'id="sidebar-{self.bobs.public_id}"')

        post = await self.async_client.post(self.url("messages", self.bobs), {"body": "hi"}, **HTMX)
        self.assertEqual(post.status_code, 403)
        react = await self.async_client.post(
            reverse("chat:react", kwargs={"slug": "acme", "conversation_id": self.bobs.public_id, "message_ts": message.ts}),
            {"emoji": "👍"}, **HTMX,
        )
        self.assertEqual(react.status_code, 403)

        await self.async_client.post(self.url("channel_archive", self.bobs))  # Unarchive.
        post = await self.async_client.post(self.url("messages", self.bobs), {"body": "back"}, **HTMX)
        self.assertEqual(post.status_code, 200)

    async def test_delete_needs_the_name(self):
        await Message.objects.acreate(conversation=self.bobs, author=self.bob_member, body="x")
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.post(self.url("channel_delete", self.bobs), {"confirm": "nope"})).status_code, 400)
        response = await self.async_client.post(self.url("channel_delete", self.bobs), {"confirm": "#bobs"})
        self.assertRedirects(response, self.url("conversation", self.general), fetch_redirect_response=False)
        self.assertFalse(await Conversation.objects.filter(pk=self.bobs.pk).aexists())
        self.assertFalse(await Message.objects.filter(body="x").aexists())


class PrivateChannelTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.secret = Conversation.objects.create(
            workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True, created_by=cls.alice_member
        )
        ConversationMember.objects.create(conversation=cls.secret, member=cls.alice_member)
        cls.message = Message.objects.create(conversation=cls.secret, author=cls.alice_member, body="classified")

    def message_url(self, name: str) -> str:
        return reverse(
            f"chat:{name}",
            kwargs={"slug": "acme", "conversation_id": self.secret.public_id, "message_ts": self.message.ts},
        )

    async def test_admins_can_read_list_and_join(self):
        carol = await sync_to_async(User.objects.create_user)("carol")
        carol_member = await Member.objects.acreate(workspace=self.workspace, kind=Member.Kind.HUMAN, user=carol, display_name="Carol", role=Member.Role.ADMIN)
        await self.async_client.aforce_login(carol)
        page = await self.async_client.get(self.url("conversation", self.secret))
        self.assertContains(page, "classified")
        self.assertContains(page, "As an admin, you can read and join it.")
        self.assertContains(page, "Join channel")
        self.assertContains(await self.async_client.get(self.url("channel_browse"), **HTMX), "secret")
        self.assertContains(await self.async_client.get(self.url("switcher"), **HTMX), "secret")
        names = [c["name"] for c in (await self.async_client.get(self.url("channel_candidates"))).json()]
        self.assertIn("secret", names)
        # A mention of it elsewhere names it for her.
        await Message.objects.acreate(conversation=self.general, author=self.bob_member, body=f"see <#{self.secret.public_id}>")
        self.assertContains(await self.async_client.get(self.url("conversation", self.general)), "</svg>secret</a>")

        joined = await self.async_client.post(self.url("join", self.secret))
        self.assertRedirects(joined, self.url("conversation", self.secret), fetch_redirect_response=False)
        self.assertTrue(await ConversationMember.objects.filter(conversation=self.secret, member=carol_member).aexists())

        # DMs stay private, even to admins.
        dm = await sync_to_async(get_or_create_dm)(self.bob_member, self.alice_member)
        self.assertEqual((await self.async_client.get(self.url("conversation", dm))).status_code, 404)

    async def test_invisible_to_non_members_everywhere(self):
        await self.async_client.aforce_login(self.bob)
        for url, method in [
            (self.url("conversation", self.secret), "get"),
            (self.url("messages", self.secret) + "?before=999", "get"),
            (self.url("channel_details", self.secret), "get"),
            (self.message_url("thread"), "get"),
            (self.message_url("react"), "post"),
            (self.url("join", self.secret), "post"),
        ]:
            response = await getattr(self.async_client, method)(url, {"emoji": "👍"} if method == "post" else None, **HTMX)
            self.assertEqual(response.status_code, 404, url)
        browse = await self.async_client.get(self.url("channel_browse"), **HTMX)
        self.assertNotContains(browse, "secret")

    async def test_members_see_it_with_a_lock(self):
        await self.async_client.aforce_login(self.alice)
        page = await self.async_client.get(self.url("conversation", self.secret))
        self.assertContains(page, "classified")
        self.assertContains(page, 'aria-label="Private channel"')
        self.assertContains(page, "Only people who've been added can see it.")
        browse = await self.async_client.get(self.url("channel_browse"), **HTMX)
        self.assertContains(browse, self.url("conversation", self.secret))

    async def test_members_add_people(self):
        await self.async_client.aforce_login(self.alice)
        modal = await self.async_client.get(self.url("channel_details", self.secret) + "?tab=members", **HTMX)
        self.assertContains(modal, "Add people")
        response = await self.async_client.post(self.url("channel_add", self.secret), {"member": self.bob_member.pk}, **HTMX)
        self.assertContains(response, 'id="channel-details"')
        await self.async_client.aforce_login(self.bob)
        self.assertContains(await self.async_client.get(self.url("conversation", self.secret)), "classified")

    async def test_last_member_cannot_leave(self):
        await self.async_client.aforce_login(self.alice)
        self.assertEqual((await self.async_client.post(self.url("leave", self.secret))).status_code, 403)

    async def test_create_private_and_change_privacy(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(self.url("channel_new"), {"name": "hush", "is_private": "on"}, **HTMX)
        hush = await Conversation.objects.aget(name="hush")
        self.assertTrue(hush.is_private)
        self.assertEqual(response["HX-Redirect"], self.url("conversation", hush))

        bobs = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="bobs", created_by=self.bob_member)
        await ConversationMember.objects.acreate(conversation=bobs, member=self.bob_member)
        response = await self.async_client.post(self.url("channel_privacy", bobs), {"private": "1"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url("conversation", bobs))
        await bobs.arefresh_from_db()
        self.assertTrue(bobs.is_private)
        await self.async_client.post(self.url("channel_privacy", bobs), {"private": "0"}, **HTMX)
        await bobs.arefresh_from_db()
        self.assertFalse(bobs.is_private)  # And back: its history is now visible to everyone.
        # #general can never be private.
        refused = await self.async_client.post(self.url("channel_privacy", self.general), {"private": "1"})
        self.assertEqual(refused.status_code, 403)

    async def test_admins_outside_a_channel_cant_lock_themselves_out(self):
        bobs = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="bobs", created_by=self.bob_member)
        await self.async_client.aforce_login(self.alice)  # Owner, not in #bobs.
        response = await self.async_client.post(self.url("channel_privacy", bobs), {"private": "1"})
        self.assertEqual(response.status_code, 403)
        await bobs.arefresh_from_db()
        self.assertFalse(bobs.is_private)

    async def test_no_live_events_for_non_members(self):
        stream = await LiveEventTests.open_stream(self, self.bob, self.general)
        hub.publish(self.workspace.pk, Event("message.created", self.secret.pk, self.message.pk))
        hub.publish(self.workspace.pk, Event("reaction.changed", self.secret.pk, self.message.pk))
        marker = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="marker")
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, marker.pk))
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertIn("marker", chunk)
        self.assertNotIn("classified", chunk)

    async def test_open_stream_on_private_channel_requires_membership(self):
        # A stream opened with ?open=<private id> by a non-member gets no open conversation.
        await ConversationMember.objects.acreate(conversation=self.general, member=self.bob_member)
        stream = await LiveEventTests.open_stream(self, self.bob, self.secret)
        reply = await Message.objects.acreate(conversation=self.secret, author=self.alice_member, body="more secrets")
        hub.publish(self.workspace.pk, Event("message.created", self.secret.pk, reply.pk))
        marker = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="marker")
        hub.publish(self.workspace.pk, Event("message.created", self.general.pk, marker.pk))
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertIn(f'id="sidebar-{self.general.public_id}"', chunk)  # The marker's unread update...
        self.assertNotIn("more secrets", chunk)  # ...is the first event Bob gets.


class MarkdownTests(SimpleTestCase):
    def render(self, text: str) -> str:
        from chat.markdown import render

        return render(text)

    def test_formatting(self):
        html = self.render("**b** _i_ ~~s~~ `c`\n- one\n- two\n\n> q\n\n```\nx<y\n```")
        for fragment in ("<strong>b</strong>", "<em>i</em>", "<s>s</s>", "<code>c</code>", "<li>one</li>", "<blockquote>", "x&lt;y"):
            self.assertIn(fragment, html)

    def test_html_and_unsafe_links_are_neutralised(self):
        html = self.render('<script>alert(1)</script> <img src=x onerror=alert(1)> [x](javascript:alert(1)) ![i](http://e.com/i.png)')
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)
        self.assertNotIn('href="javascript:', html)
        self.assertIn("&lt;script&gt;", html)

    def test_links_open_in_a_new_tab(self):
        html = self.render("see https://example.com")
        self.assertIn('href="https://example.com" target="_blank" rel="noopener noreferrer nofollow"', html)

    def test_edited_label_sits_in_the_last_paragraph(self):
        from chat.templatetags.chat import message_html

        message = Message(body="hello", edited_at=timezone.now())
        self.assertRegex(message_html(message), r"^<p>hello <span[^>]*>\(edited\)</span></p>$")


class EmojiTests(SimpleTestCase):
    def test_any_picker_emoji_is_accepted(self):
        from chat.emoji import QUICK_REACTIONS, is_emoji

        for emoji in ["👍", "❤️", "🔥", "🫠", "🇯🇵", *QUICK_REACTIONS]:
            self.assertTrue(is_emoji(emoji), emoji)
        for value in ["", "x", "👍👍", "<b>", "👋🏽"]:  # Skin tones aren't offered yet.
            self.assertFalse(is_emoji(value), value)


class SidebarTabTests(ChatTestCase):
    async def test_dms_tab_lists_dms_with_previews_until_a_channel_opens(self):
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        await Message.objects.acreate(conversation=dm, author=self.alice_member, body="see you at 3")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("dms"))
        self.assertRedirects(response, self.url("conversation", dm), fetch_redirect_response=False)
        page = await self.async_client.get(self.url("conversation", dm))
        self.assertContains(page, 'id="dm-panel-list"')
        self.assertContains(page, "You: see you at 3")
        self.assertNotContains(page, 'id="sidebar-nav"')

        channel = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(channel, 'id="sidebar-nav"')  # Back on Home.
        self.assertNotContains(channel, 'id="dm-panel-list"')

    async def test_dms_tab_without_dms(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("dms"))
        self.assertContains(response, "No direct messages yet")

    async def test_sending_in_the_dms_tab_refreshes_its_preview(self):
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        await self.async_client.aforce_login(self.alice)
        await self.async_client.get(self.url("dms"))
        response = await self.async_client.post(self.url("messages", dm), {"body": "on my way"}, **HTMX)
        self.assertContains(response, 'id="dm-panel-list" class="flex-1 overflow-y-auto pb-3" hx-swap-oob="true"')
        self.assertContains(response, "You: on my way")


class SwitcherTests(ChatTestCase):
    async def test_lists_readable_channels_and_people(self):
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("switcher"), **HTMX)
        self.assertContains(response, self.url("conversation", self.side))
        self.assertNotContains(response, self.url("conversation", secret))
        self.assertContains(response, "Alice")
        self.assertContains(response, "data-switcher-input")


class MentionRenderingTests(ChatTestCase):
    async def test_mentions_render_with_current_names_and_highlight_the_viewer(self):
        message = await Message.objects.acreate(
            conversation=self.general, author=self.bob_member, body=f"hi <@{self.alice_member.pk}> and <!here> :tada: `<@{self.bob_member.pk}>`"
        )
        await self.async_client.aforce_login(self.alice)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, f'class="mention mention-self" data-mention="{self.alice_member.pk}"')
        self.assertContains(page, "@Alice")
        self.assertContains(page, '<span class="mention mention-all" data-mention="here">@here</span>')
        self.assertContains(page, "🎉")
        self.assertContains(page, f"<code>&lt;@{self.bob_member.pk}&gt;</code>")  # Not a mention inside code.
        self.assertContains(page, "border-[#f2c744]")  # The message is highlighted for Alice.
        self.assertTrue(message.pk)

    async def test_mentions_of_other_workspaces_members_render_as_unknown(self):
        other = await sync_to_async(create_workspace)(user=self.bob, name="Other")
        stranger = await other.members.aget(user=self.bob)
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body=f"<@{stranger.pk}>")
        await self.async_client.aforce_login(self.alice)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, '<span class="mention">@unknown</span>')

    async def test_mention_candidates(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("mention_candidates"))
        names = [m["name"] for m in response.json()]
        self.assertEqual(sorted(names), ["Alice", "Bob"])
        self.assertEqual(set(response.json()[0]), {"id", "name", "title", "agent", "initials", "color"})


class MentionParsingTests(SimpleTestCase):
    def test_mentioned_ids_skip_code(self):
        from chat.markdown import mentioned_ids

        self.assertEqual(mentioned_ids("<@1> `<@2>` ```\n<@3>\n``` <!channel> <!nope>"), ({1}, {"channel"}))


class ActivityTests(ChatTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.carol = User.objects.create_user("carol")
        cls.carol_member = Member.objects.create(workspace=cls.workspace, kind="human", user=cls.carol, display_name="Carol")
        for m in (cls.bob_member, cls.carol_member):
            ConversationMember.objects.get_or_create(conversation=cls.general, member=m)
        cls.secret = Conversation.objects.create(workspace=cls.workspace, kind="channel", name="secret", is_private=True)
        ConversationMember.objects.create(conversation=cls.secret, member=cls.alice_member)

    async def post(self, user, conversation, body, parent=None):
        await self.async_client.aforce_login(user)
        if parent is None:
            url = self.url("messages", conversation)
        else:
            url = reverse("chat:reply", kwargs={"slug": "acme", "conversation_id": conversation.public_id, "message_ts": parent.ts})
        response = await self.async_client.post(url, {"body": body}, **HTMX)
        self.assertEqual(response.status_code, 200)
        return await Message.objects.alatest("id")

    async def recipients(self, message, kind=None):
        qs = Activity.objects.filter(message=message)
        if kind:
            qs = qs.filter(kind=kind)
        return sorted([a.recipient_id async for a in qs])

    async def test_mentions(self):
        bob, carol = self.bob_member.pk, self.carol_member.pk
        message = await self.post(self.alice, self.general, f"<@{bob}> <@{self.alice_member.pk}> `<@{carol}>`")
        self.assertEqual(await self.recipients(message), [bob])  # Not yourself, not inside code.
        # A public channel reaches mentioned people who aren't in it; a private one doesn't.
        side = await self.post(self.alice, self.side, f"<@{bob}>")
        self.assertEqual(await self.recipients(side), [bob])
        secret = await self.post(self.alice, self.secret, f"<@{bob}>")
        self.assertEqual(await self.recipients(secret), [])

    async def test_channel_and_here(self):
        message = await self.post(self.alice, self.general, "<!channel>")
        self.assertEqual(await self.recipients(message), sorted([self.bob_member.pk, self.carol_member.pk]))
        with hub.subscribe(self.workspace.pk, self.carol_member.pk):
            here = await self.post(self.alice, self.general, "<!here>")
        self.assertEqual(await self.recipients(here), [self.carol_member.pk])

    async def test_thread_replies_reach_the_thread(self):
        parent = await self.post(self.alice, self.general, "parent")
        first = await self.post(self.bob, self.general, "first reply", parent=parent)
        self.assertEqual(await self.recipients(first, "reply"), [self.alice_member.pk])
        second = await self.post(self.carol, self.general, f"<@{self.bob_member.pk}> agreed", parent=parent)
        self.assertEqual(await self.recipients(second, "reply"), [self.alice_member.pk])
        self.assertEqual(await self.recipients(second, "mention"), [self.bob_member.pk])

    async def test_reactions(self):
        message = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="ship it")
        url = reverse("chat:react", kwargs={"slug": "acme", "conversation_id": self.general.public_id, "message_ts": message.ts})
        await self.async_client.aforce_login(self.bob)
        await self.async_client.post(url, {"emoji": "🚀"}, **HTMX)
        activity = await Activity.objects.aget(message=message)
        self.assertEqual((activity.recipient_id, activity.kind, activity.detail), (self.alice_member.pk, "reaction", "🚀"))
        await self.async_client.post(url, {"emoji": "🚀"}, **HTMX)  # Removed again.
        self.assertFalse(await Activity.objects.filter(message=message).aexists())

    async def test_badges_and_reading(self):
        await self.post(self.alice, self.side, f"hey <@{self.bob_member.pk}>")
        await ConversationMember.objects.acreate(conversation=self.side, member=self.bob_member)
        await self.async_client.aforce_login(self.bob)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, 'aria-label="1 mention"')
        self.assertRegex(page.content.decode(), r'id="activity-badge"[^>]*>1</span>')
        await self.async_client.get(self.url("conversation", self.side))  # Opening it reads the mention.
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertNotContains(page, 'aria-label="1 mention"')
        self.assertRegex(page.content.decode(), r'id="activity-badge"[^>]*></span>')

    async def test_activity_tab(self):
        message = await self.post(self.alice, self.general, f"look <@{self.bob_member.pk}>")
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.get(self.url("activity"))
        self.assertEqual(response.status_code, 302)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, 'id="activity-list"')
        self.assertContains(page, "look @Bob")
        self.assertContains(page, "data-activity-unread")
        activity = await Activity.objects.aget(message=message)
        opened = await self.async_client.get(reverse("chat:activity_open", kwargs={"slug": "acme", "activity_id": activity.pk}))
        self.assertRedirects(opened, f"{self.url('conversation', self.general)}?message={message.ts}", fetch_redirect_response=False)
        await activity.arefresh_from_db()
        self.assertIsNotNone(activity.read_at)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, "look @Bob")  # Read items stay in the list...
        self.assertNotContains(page, "<li data-activity-kind=\"mention\" data-activity-unread")  # ...marked read.
        self.assertContains(page, "Only show unread")
        # Someone else's activity is a 404.
        await self.async_client.aforce_login(self.carol)
        missing = await self.async_client.get(reverse("chat:activity_open", kwargs={"slug": "acme", "activity_id": activity.pk}))
        self.assertEqual(missing.status_code, 404)

    async def test_read_all(self):
        await self.post(self.alice, self.general, f"<@{self.bob_member.pk}>")
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(self.url("activity_read_all"), **HTMX)
        self.assertContains(response, 'id="activity-badge" hx-swap-oob="true"')
        self.assertFalse(await Activity.objects.filter(recipient=self.bob_member, read_at=None).aexists())

    async def test_jump_to_an_old_message(self):
        messages = [Message(conversation=self.general, author=self.alice_member, body=f"m{i}") for i in range(PAGE_SIZE + 30)]
        await Message.objects.abulk_create(messages)
        target = await Message.objects.aget(body="m20")
        await self.async_client.aforce_login(self.bob)
        page = await self.async_client.get(self.url("conversation", self.general), {"message": target.ts})
        self.assertRegex(page.content.decode(), rf'id="message-{target.pk}"[^>]*data-highlight')
        self.assertContains(page, "?before=")  # Older history still pages in.
        plain = await self.async_client.get(self.url("conversation", self.general))
        self.assertNotContains(plain, f'id="message-{target.pk}"')

    async def test_notification_preferences(self):
        await self.async_client.aforce_login(self.bob)
        response = await self.async_client.post(self.url("notify", self.general), {"level": "mute"}, **HTMX)
        self.assertContains(response, 'id="notify-menu"')
        self.assertContains(response, 'aria-label="Muted"')
        membership = await ConversationMember.objects.aget(conversation=self.general, member=self.bob_member)
        self.assertEqual(membership.notify, "mute")
        await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="quiet")
        page = await self.async_client.get(self.url("conversation", self.side))
        item = page.content.decode().split(f'id="sidebar-{self.general.public_id}"')[1].split("</li>")[0]
        self.assertNotIn("font-black", item)  # Muted channels never look unread.
        self.assertIn("opacity-50", item)
        bad = await self.async_client.post(self.url("notify", self.general), {"level": "loud"}, **HTMX)
        self.assertEqual(bad.status_code, 400)
        outsider = await self.async_client.post(self.url("notify", self.side), {"level": "all"}, **HTMX)
        self.assertEqual(outsider.status_code, 403)


class NotificationTests(LiveEventTests):
    async def test_mentions_notify_and_mute_silences(self):
        import json

        await ConversationMember.objects.acreate(conversation=self.general, member=self.bob_member)
        stream = await self.open_stream(self.bob, self.side)
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.url("messages", self.general), {"body": f"ping <@{self.bob_member.pk}>"}, **HTMX)
        chunks = await self.next_event(stream) + await self.next_event(stream)
        self.assertIn('id="activity-badge" hx-swap-oob="true"', chunks)
        note = json.loads(chunks.split("event: notify\ndata: ")[1].split("\n")[0])
        self.assertEqual(note["title"], "#general")
        self.assertEqual(note["body"], "Alice: ping @Bob")
        self.assertIn("?message=", note["url"])

    async def test_plain_channel_messages_only_notify_with_all(self):
        await ConversationMember.objects.acreate(conversation=self.general, member=self.bob_member, notify="all")
        stream = await self.open_stream(self.bob, self.side)
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.url("messages", self.general), {"body": "hello all"}, **HTMX)
        chunks = await self.next_event(stream) + await self.next_event(stream)
        self.assertIn("event: notify", chunks)


class SidebarSectionTests(ChatTestCase):
    HX = {"headers": {"HX-Request": "true", "HX-Current-URL": "http://testserver/w/acme/"}}

    async def sections(self):
        return [s.name async for s in SidebarSection.objects.filter(member=self.alice_member)]

    async def test_create_move_reorder_delete(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("section_new"), {"name": "Projects"}, **self.HX)
        self.assertIn("tether:close-modal", response.headers["HX-Trigger"])
        self.assertContains(response, 'id="sidebar-nav" hx-swap-oob="true"')
        await self.async_client.post(self.url("section_new"), {"name": "Agents"}, **self.HX)
        self.assertEqual(await self.sections(), ["Projects", "Agents"])
        projects = await SidebarSection.objects.aget(name="Projects")

        moved = await self.async_client.post(self.url("move_to_section", self.side), {"section": projects.pk}, **self.HX)
        nav = moved.content.decode()
        self.assertLess(nav.index("Projects"), nav.index(f'id="sidebar-{self.side.public_id}"'))
        self.assertLess(nav.index(f'id="sidebar-{self.side.public_id}"'), nav.index("Agents"))
        membership = await ConversationMember.objects.aget(conversation=self.side, member=self.alice_member)
        self.assertEqual(membership.section_id, projects.pk)

        action = reverse("chat:section_action", kwargs={"slug": "acme", "section_id": projects.pk})
        await self.async_client.post(action, {"action": "down"}, **self.HX)
        self.assertEqual(await self.sections(), ["Agents", "Projects"])
        await self.async_client.post(action, {"action": "delete"}, **self.HX)
        self.assertEqual(await self.sections(), ["Agents"])
        membership = await ConversationMember.objects.aget(conversation=self.side, member=self.alice_member)
        self.assertIsNone(membership.section_id)  # Back to Channels.

    async def test_sections_are_private(self):
        mine = await SidebarSection.objects.acreate(member=self.alice_member, name="Mine")
        await self.async_client.aforce_login(self.bob)
        edit = reverse("chat:section_edit", kwargs={"slug": "acme", "section_id": mine.pk})
        self.assertEqual((await self.async_client.get(edit, **self.HX)).status_code, 404)
        await ConversationMember.objects.acreate(conversation=self.general, member=self.bob_member)
        move = await self.async_client.post(self.url("move_to_section", self.general), {"section": mine.pk}, **self.HX)
        self.assertEqual(move.status_code, 400)
        # Not in #side, so it's not in Bob's sidebar to move.
        self.assertEqual((await self.async_client.post(self.url("move_to_section", self.side), {"section": ""}, **self.HX)).status_code, 403)

    async def test_blank_names_are_refused(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(self.url("section_new"), {"name": "  "}, **self.HX)
        self.assertContains(response, "Give the section a name")
        self.assertEqual(await self.sections(), [])


class ContextMenuTests(ChatTestCase):
    async def test_conversation_menu(self):
        await SidebarSection.objects.acreate(member=self.alice_member, name="Projects")
        await self.async_client.aforce_login(self.alice)
        menu = await self.async_client.get(self.url("context_menu", self.side), **HTMX)
        for text in ("View channel details", "Copy link", "Mute and hide", "Projects", "Leave channel"):
            self.assertContains(menu, text)
        general = await self.async_client.get(self.url("context_menu", self.general), **HTMX)
        self.assertNotContains(general, "Leave channel")

    async def test_message_menu_follows_permissions(self):
        mine = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="**mine**")
        theirs = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="theirs")
        await ConversationMember.objects.acreate(conversation=self.general, member=self.bob_member)

        def url(m):
            return reverse("chat:message_menu", kwargs={"slug": "acme", "conversation_id": self.general.public_id, "message_ts": m.ts})

        await self.async_client.aforce_login(self.bob)
        own = await self.async_client.get(url(theirs), **HTMX)
        self.assertContains(own, "Edit message")
        other = await self.async_client.get(url(mine), **HTMX)
        self.assertNotContains(other, "Edit message")
        self.assertNotContains(other, "Delete message")
        self.assertContains(other, 'data-copy="mine"')  # Copy text is plain text.
        self.assertContains(other, "Reply in thread")

    async def test_menus_need_htmx(self):
        await self.async_client.aforce_login(self.alice)
        self.assertEqual((await self.async_client.get(self.url("context_menu", self.side))).status_code, 404)


class LiveRefreshTests(ChatTestCase):
    async def test_refresh_returns_everything_out_of_band(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(
            self.url("live_refresh"), headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver{self.url('conversation', self.general)}"}
        )
        for target in ("activity-badge", "dms-badge", "sidebar-nav", "dm-panel-list", "activity-list"):
            self.assertRegex(response.content.decode(), rf'id="{target}"[^>]*hx-swap-oob="true"')
        self.assertEqual((await self.async_client.get(self.url("live_refresh"))).status_code, 404)


class CanvasTests(ChatTestCase):
    async def create(self, user, **data):
        await self.async_client.aforce_login(user)
        return await self.async_client.post(reverse("chat:document_new", kwargs={"slug": "acme", "kind": "canvas"}), data)

    async def test_new_canvas_tab_save_and_conflict(self):
        from chat.models import Canvas, Tab

        await self.async_client.aforce_login(self.alice)
        response = await self.create(self.alice, conversation=self.side.public_id, tab="1")
        canvas = await Canvas.objects.aget(conversation=self.side)
        save = reverse("chat:canvas", kwargs={"slug": "acme", "doc_id": canvas.public_id})
        self.assertRedirects(response, save, fetch_redirect_response=False)
        tab = await Tab.objects.aget(conversation=self.side)
        self.assertEqual((tab.kind, tab.canvas_id, canvas.title), ("canvas", canvas.pk, "Untitled canvas"))

        ok = await self.async_client.post(save, {"body": "# Plan\n\n- [ ] ship", "version": canvas.version})
        self.assertEqual(ok.json(), {"version": 2})
        stale = await self.async_client.post(save, {"body": "mine", "version": 1})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["body"], "# Plan\n\n- [ ] ship")
        forced = await self.async_client.post(save, {"body": "mine", "version": 1, "force": "1"})
        self.assertEqual(forced.json(), {"version": 3})

        page = await self.async_client.get(save)
        self.assertContains(page, "data-editor")
        self.assertContains(page, 'data-mode="document"')
        self.assertContains(page, f'data-active-tab="tab-{tab.pk}"')  # Its tab is the open one.

    async def test_access(self):
        from chat.models import Canvas

        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        await ConversationMember.objects.acreate(conversation=secret, member=self.alice_member)
        private = await Canvas.objects.acreate(workspace=self.workspace, conversation=secret, title="Secret plan", created_by=self.alice_member)
        public = await Canvas.objects.acreate(workspace=self.workspace, conversation=self.side, title="Side notes", body="hi")
        standalone = await Canvas.objects.acreate(workspace=self.workspace, title="Everyone's")

        def url(c):
            return reverse("chat:canvas", kwargs={"slug": "acme", "doc_id": c.public_id})

        await self.async_client.aforce_login(self.bob)  # In no channels.
        self.assertEqual((await self.async_client.get(url(private))).status_code, 404)
        view = await self.async_client.get(url(public))
        self.assertContains(view, "View only")  # A public channel's canvas, but Bob isn't in it.
        self.assertNotContains(view, 'data-mode="document"')
        self.assertEqual((await self.async_client.post(url(public), {"body": "x", "version": 1})).status_code, 403)
        self.assertEqual((await self.async_client.post(url(standalone), {"body": "x", "version": 1})).status_code, 200)

        self.assertEqual((await self.create(self.bob, conversation=self.side.public_id)).status_code, 403)
        delete = reverse("chat:document_delete", kwargs={"slug": "acme", "kind": "canvas", "doc_id": standalone.public_id})
        self.assertEqual((await self.async_client.post(delete)).status_code, 403)  # Not Bob's.

        files = await self.async_client.get(self.url("files"), follow=True)
        self.assertContains(files, "Side notes")
        self.assertContains(files, "Everyone&#x27;s")
        self.assertNotContains(files, "Secret plan")


class DrawingTests(ChatTestCase):
    def element(self, id, version, nonce=1, **extra):
        return {"id": id, "version": version, "versionNonce": nonce, "type": "rectangle", **extra}

    async def test_elements_merge_by_version(self):
        from chat.models import Drawing

        drawing = await Drawing.objects.acreate(workspace=self.workspace, title="Flow")
        url = reverse("chat:drawing_scene", kwargs={"slug": "acme", "doc_id": drawing.public_id})
        await self.async_client.aforce_login(self.alice)

        async def post(elements, **extra):
            return await self.async_client.post(url, {"elements": elements, **extra}, content_type="application/json")

        self.assertEqual((await post([self.element("a", 1), self.element("b", 2)])).json(), {"version": 2})
        # Bob's older copy of "a" loses; his new "c" and newer "b" win.
        await self.async_client.aforce_login(self.bob)
        await post([self.element("a", 1, nonce=5, x=99), self.element("b", 3, x=7), self.element("c", 1)])
        scene = (await self.async_client.get(url)).json()
        by_id = {e["id"]: e for e in scene["elements"]}
        self.assertEqual(set(by_id), {"a", "b", "c"})
        self.assertNotIn("x", by_id["a"])
        self.assertEqual(by_id["b"]["x"], 7)
        unchanged = await post([self.element("c", 1)])
        self.assertEqual(unchanged.json()["version"], scene["version"])  # Nothing new, no new version.
        bad = await post([{"id": "z"}])
        self.assertEqual(bad.status_code, 400)

    async def test_preview_is_served_without_scripts(self):
        from chat.models import Drawing

        drawing = await Drawing.objects.acreate(workspace=self.workspace, title="Flow", preview_svg="<svg><script>alert(1)</script></svg>")
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(reverse("chat:drawing_preview", kwargs={"slug": "acme", "doc_id": drawing.public_id}))
        self.assertEqual(response["Content-Type"], "image/svg+xml")
        self.assertIn("sandbox", response["Content-Security-Policy"])
        self.assertIn("default-src 'none'", response["Content-Security-Policy"])

    async def test_page_and_live_event(self):
        import json

        from chat.models import Drawing

        drawing = await Drawing.objects.acreate(workspace=self.workspace, conversation=self.general, title="Flow")
        stream = await LiveEventTests.open_stream(self, self.alice, self.side)
        await ConversationMember.objects.aget_or_create(conversation=self.general, member=self.bob_member)
        await self.async_client.aforce_login(self.bob)
        page = await self.async_client.get(reverse("chat:drawing", kwargs={"slug": "acme", "doc_id": drawing.public_id}))
        self.assertContains(page, "vendor/excalidraw/excalidraw.js")
        self.assertContains(page, 'id="drawing-scene"')
        url = reverse("chat:drawing_scene", kwargs={"slug": "acme", "doc_id": drawing.public_id})
        await self.async_client.post(url, {"elements": [self.element("a", 1)]}, content_type="application/json")
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertTrue(chunk.startswith("event: doc\n"))
        payload = json.loads(chunk.split("data: ")[1])
        self.assertEqual((payload["kind"], payload["id"], payload["version"], payload["by"]), ("drawing", drawing.public_id, 2, "Bob"))


class DocumentCardTests(ChatTestCase):
    async def test_links_render_cards_without_leaking_private_titles(self):
        from chat.models import Canvas, Drawing

        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        hidden = await Canvas.objects.acreate(workspace=self.workspace, conversation=secret, title="Secret plan")
        shown = await Drawing.objects.acreate(workspace=self.workspace, title="Architecture")
        await Message.objects.acreate(
            conversation=self.general,
            author=self.alice_member,
            body=f"see http://testserver/w/acme/canvases/{hidden.pk}/ and http://testserver/w/acme/drawings/{shown.public_id}/",
        )
        await self.async_client.aforce_login(self.bob)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, "Architecture")
        self.assertContains(page, "A canvas in a private conversation")
        self.assertNotContains(page, "Secret plan")
        # Alice owns the workspace: admins see private channels, so she sees the card.
        await self.async_client.aforce_login(self.alice)
        self.assertContains(await self.async_client.get(self.url("conversation", self.general)), "Secret plan")

    async def test_share_posts_a_link(self):
        from chat.models import Canvas

        canvas = await Canvas.objects.acreate(workspace=self.workspace, title="Roadmap")
        share = reverse("chat:document_share", kwargs={"slug": "acme", "kind": "canvas", "doc_id": canvas.public_id})
        await self.async_client.aforce_login(self.alice)
        modal = await self.async_client.get(share, **HTMX)
        self.assertContains(modal, self.general.public_id)
        response = await self.async_client.post(share, {"conversation": self.general.public_id, "note": "Please review"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url("conversation", self.general))
        message = await Message.objects.alatest("id")
        self.assertEqual(message.body, f"Please review\nhttp://testserver/w/acme/canvases/{canvas.public_id}/")
        refused = await self.async_client.post(share, {"conversation": "CNOTMINE000"}, **HTMX)
        self.assertEqual(refused.status_code, 400)


class TabTests(ChatTestCase):
    def tab_url(self, name, **kwargs):
        return reverse(f"chat:{name}", kwargs={"slug": "acme", "conversation_id": self.side.public_id, **kwargs})

    async def test_links_folders_and_moving(self):
        from chat.models import Drawing, Tab

        await self.async_client.aforce_login(self.alice)
        new_link = self.tab_url("tab_new", kind="link")
        self.assertContains(await self.async_client.get(new_link, **HTMX), "Add a link")
        bad = await self.async_client.post(new_link, {"url": "javascript:alert(1)"}, **HTMX)
        self.assertContains(bad, "Enter a web address")
        response = await self.async_client.post(new_link, {"url": "www.example.com/docs", "emoji": "📘"}, **HTMX)
        self.assertIn("tether:tabs-changed", response["HX-Trigger"])
        link = await Tab.objects.aget(kind="link")
        self.assertEqual((link.url, link.title, link.emoji), ("https://www.example.com/docs", "example.com", "📘"))
        await self.async_client.post(self.tab_url("tab_new", kind="folder"), {"title": "Plans"}, **HTMX)
        folder = await Tab.objects.aget(kind="folder")
        drawing = await Drawing.objects.acreate(workspace=self.workspace, conversation=self.side, title="Flow")

        bar = await self.async_client.get(self.tab_url("tab_bar") + "?active=files", **HTMX)
        self.assertContains(bar, "example.com")
        self.assertContains(bar, "Plans")
        self.assertContains(bar, 'data-active-tab="files"')

        action = self.tab_url("tab_action", tab_id=link.pk)
        await self.async_client.post(action, {"action": "move", "folder": folder.pk})
        await link.arefresh_from_db()
        self.assertEqual((link.folder_id, link.position), (folder.pk, 0))
        menu = await self.async_client.get(self.tab_url("tab_folder", tab_id=folder.pk), **HTMX)
        self.assertContains(menu, "https://www.example.com/docs")
        self.assertEqual((await self.async_client.post(self.tab_url("tab_action", tab_id=folder.pk), {"action": "move", "folder": folder.pk})).status_code, 400)

        pin = await self.async_client.post(self.tab_url("tab_pin"), {"kind": "drawing", "id": drawing.public_id})
        self.assertContains(pin, "Remove from tabs")
        drawing_tab = await Tab.objects.aget(kind="drawing")
        await self.async_client.post(self.tab_url("tab_action", tab_id=drawing_tab.pk), {"action": "left"})
        order = [t async for t in Tab.objects.filter(folder=None).values_list("kind", flat=True)]
        self.assertEqual(order, ["drawing", "folder"])

        edit = await self.async_client.post(self.tab_url("tab_action", tab_id=folder.pk), {"action": "remove", "from": "edit"})
        self.assertContains(edit, "tabs-edit-body")
        self.assertFalse(await Tab.objects.filter(kind__in=["folder", "link"]).aexists())  # The link went with its folder.
        await drawing.adelete()
        self.assertFalse(await Tab.objects.aexists())

    async def test_only_members_change_tabs(self):
        await self.async_client.aforce_login(self.bob)  # Not in #side, but it's public.
        response = await self.async_client.post(self.tab_url("tab_new", kind="link"), {"url": "https://example.com"}, **HTMX)
        self.assertEqual(response.status_code, 403)
        page = await self.async_client.get(self.tab_url("conversation_files"))
        self.assertContains(page, "conversation-tabs")
        self.assertNotContains(page, "Add a tab")

    async def test_changes_reach_open_pages(self):
        import json

        stream = await LiveEventTests.open_stream(self, self.bob, self.side)
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.tab_url("tab_new", kind="folder"), {"title": "Plans"}, **HTMX)
        chunk = await LiveEventTests.next_event(self, stream)
        self.assertTrue(chunk.startswith("event: tabs\n"))
        self.assertEqual(json.loads(chunk.split("data: ")[1]), {"conversation": self.side.public_id})


def png(width=40, height=20) -> bytes:
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (width, height), "red").save(out, "PNG")
    return out.getvalue()


class UploadTests(ChatTestCase):
    def setUp(self):
        import tempfile

        from django.test import override_settings

        self.media = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media.name)
        self.settings_override.enable()

    def tearDown(self):
        self.settings_override.disable()
        self.media.cleanup()

    async def upload(self, name, content, **target):
        from django.core.files.uploadedfile import SimpleUploadedFile

        file = SimpleUploadedFile(name, content)
        return await self.async_client.post(reverse("chat:upload_new", kwargs={"slug": "acme"}), {"file": file, **target})

    async def body(self, response) -> bytes:
        return b"".join([chunk async for chunk in response.streaming_content])

    async def test_attach_to_message_and_access(self):
        import os

        from chat.models import Upload

        await self.async_client.aforce_login(self.alice)
        image = (await self.upload("shot.png", png(800, 400), conversation=self.side.public_id)).json()
        self.assertEqual((image["is_image"], image["width"], image["height"]), (True, 800, 400))
        page = await self.upload("../evil.html", b"<script>alert(1)</script>", conversation=self.side.public_id)
        evil = page.json()
        self.assertEqual(evil["name"], "evil.html")
        self.assertFalse(evil["is_image"])

        # Unsent: only the uploader can see it.
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(image["url"])).status_code, 404)
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(image["url"])
        self.assertEqual((response["Content-Type"], await self.body(response)), ("image/png", png(800, 400)))

        # A message with files and no text; other people's uploads can't be attached.
        sent = await self.async_client.post(self.url("messages", self.side), {"body": "", "upload": [image["id"], evil["id"]]}, **HTMX)
        self.assertContains(sent, 'width="360" height="180"')  # Scaled to fit under the message.
        self.assertContains(sent, "evil.html")
        message = await Message.objects.alatest("id")
        self.assertEqual(await message.uploads.acount(), 2)
        empty = await self.async_client.post(self.url("messages", self.side), {"body": "", "upload": [image["id"]]}, **HTMX)
        self.assertEqual(empty.status_code, 400)  # Already sent: nothing to attach.

        await self.async_client.aforce_login(self.bob)  # Can read #side, a public channel.
        download = await self.async_client.get(evil["url"])
        self.assertEqual(download["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", download["Content-Disposition"])
        self.assertIn("sandbox", download["Content-Security-Policy"])
        files = await self.async_client.get(self.url("conversation_files", self.side))
        self.assertContains(files, "shot.png")

        path = (await Upload.objects.aget(pk=image["id"])).file.path
        self.assertTrue(os.path.exists(path))
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(reverse("chat:message_delete", kwargs={"slug": "acme", "conversation_id": self.side.public_id, "message_ts": message.ts}), **HTMX)
        self.assertFalse(os.path.exists(path))  # Deleting the message deletes its files.

    async def test_private_and_canvas_uploads(self):
        from chat.models import Canvas

        secret = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="secret", is_private=True)
        await ConversationMember.objects.acreate(conversation=secret, member=self.alice_member)
        await self.async_client.aforce_login(self.bob)
        refused = await self.upload("a.txt", b"hi", conversation=secret.public_id)
        self.assertEqual(refused.status_code, 403)

        canvas = await Canvas.objects.acreate(workspace=self.workspace, conversation=secret, title="Plan")
        await self.async_client.aforce_login(self.alice)
        image = (await self.upload("diagram.png", png(), canvas=canvas.public_id)).json()
        save = reverse("chat:canvas", kwargs={"slug": "acme", "doc_id": canvas.public_id})
        await self.async_client.post(save, {"body": f"![diagram]({image['url']})", "version": 1})
        page = await self.async_client.get(save)
        self.assertContains(page, f'<img src="{image["url"]}" alt="diagram"')
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(image["url"])).status_code, 404)


class DeletingTests(UploadTests):
    async def test_delete_shared_file_and_menus(self):
        from chat.models import Canvas, Tab, Upload

        await self.async_client.aforce_login(self.alice)
        image = (await self.upload("shot.png", png(), conversation=self.side.public_id)).json()
        await self.async_client.post(self.url("messages", self.side), {"body": "", "upload": [image["id"]]}, **HTMX)
        message = await Message.objects.alatest("id")

        await self.async_client.aforce_login(self.bob)  # Can see it, but didn't share it.
        delete = reverse("chat:upload_delete", kwargs={"slug": "acme", "upload_id": image["id"]})
        menu = await self.async_client.get(reverse("chat:file_menu", kwargs={"slug": "acme", "kind": "upload", "item_id": image["id"]}), **HTMX)
        self.assertContains(menu, "View message")
        self.assertNotContains(menu, "Delete file")
        self.assertEqual((await self.async_client.post(delete, **HTMX)).status_code, 403)

        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(delete, **HTMX)
        self.assertEqual(response["HX-Refresh"], "true")
        self.assertFalse(await Upload.objects.aexists())
        self.assertFalse(await Message.objects.filter(pk=message.pk).aexists())  # Nothing left in it.

        canvas = await Canvas.objects.acreate(workspace=self.workspace, conversation=self.side, title="Plan", created_by=self.alice_member)
        tab = await Tab.objects.acreate(conversation=self.side, kind="canvas", canvas=canvas)
        tab_menu = await self.async_client.get(
            reverse("chat:tab_menu", kwargs={"slug": "acme", "conversation_id": self.side.public_id, "tab_id": tab.pk}), **HTMX
        )
        self.assertContains(tab_menu, "Remove from tabs")
        self.assertContains(tab_menu, "Delete canvas")
        files = self.url("conversation_files", self.side)
        gone = await self.async_client.post(
            reverse("chat:document_delete", kwargs={"slug": "acme", "kind": "canvas", "doc_id": canvas.public_id}), {"next": files}
        )
        self.assertRedirects(gone, files, fetch_redirect_response=False)
        self.assertFalse(await Tab.objects.aexists())

    async def test_drawing_page_has_no_separate_toolbar(self):
        from chat.models import Drawing

        drawing = await Drawing.objects.acreate(workspace=self.workspace, conversation=self.side, title="Flow", created_by=self.alice_member)
        await self.async_client.aforce_login(self.alice)
        page = await self.async_client.get(reverse("chat:drawing", kwargs={"slug": "acme", "doc_id": drawing.public_id}))
        self.assertContains(page, "data-drawing-title")
        self.assertContains(page, "data-doc-delete")
        self.assertContains(page, "forms-extras.excalidrawlib")
        self.assertNotContains(page, "data-doc-conflict")  # The canvas toolbar's.


class SlackIdTests(ChatTestCase):
    async def test_message_ts_and_permalinks(self):
        import re

        first, second = await Message.objects.abulk_create(
            [Message(conversation=self.general, author=self.alice_member, body=f"m{i}") for i in range(2)]
        )
        self.assertRegex(first.ts, r"^\d{10}\.\d{6}$")
        self.assertLess(first.ts, second.ts)  # Same instant, still distinct.
        reply = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="r", parent=first)
        kwargs = {"slug": "acme", "conversation_id": self.general.public_id}
        link = reverse("chat:message", kwargs={**kwargs, "message_ts": first.ts})
        self.assertEqual(link, f"/w/acme/{self.general.public_id}/p{first.ts.replace('.', '')}/")

        await self.async_client.aforce_login(self.alice)
        self.assertRedirects(await self.async_client.get(link), f"{self.url('conversation', self.general)}?message={first.ts}", fetch_redirect_response=False)
        thread = reverse("chat:thread", kwargs={**kwargs, "message_ts": first.ts})
        reply_link = reverse("chat:message", kwargs={**kwargs, "message_ts": reply.ts})
        self.assertRedirects(await self.async_client.get(reply_link), f"{thread}?reply={reply.ts}", fetch_redirect_response=False)
        menu = await self.async_client.get(reverse("chat:message_menu", kwargs={**kwargs, "message_ts": first.ts}), **HTMX)
        self.assertContains(menu, f"http://testserver{link}")  # Copy link is the permalink.
        page = await self.async_client.get(thread, {"reply": reply.ts})
        self.assertRegex(page.content.decode(), rf'id="message-{reply.pk}"[^>]*data-highlight')
        self.assertEqual((await self.async_client.get(f"/w/acme/{self.general.public_id}/messages/{first.pk}/")).status_code, 404)
        self.assertFalse(re.search(rf"messages/{first.pk}/", (await self.async_client.get(self.url("conversation", self.general))).content.decode()))

    async def test_document_ids_and_old_links(self):
        from chat.models import Canvas, Drawing

        canvas = await Canvas.objects.acreate(workspace=self.workspace, title="Plan")
        drawing = await Drawing.objects.acreate(workspace=self.workspace, title="Flow")
        self.assertRegex(canvas.public_id, r"^F[0-9A-Z]{10}$")
        self.assertNotEqual(canvas.public_id, drawing.public_id)
        canvas.workspace = self.workspace
        self.assertEqual(canvas.get_absolute_url(), f"/w/acme/canvases/{canvas.public_id}/")
        await self.async_client.aforce_login(self.alice)
        old = await self.async_client.get(f"/w/acme/drawings/{drawing.pk}/")
        self.assertRedirects(old, f"/w/acme/drawings/{drawing.public_id}/", status_code=301, fetch_redirect_response=False)
        self.assertEqual((await self.async_client.get(f"/w/acme/canvases/{canvas.pk + 1000}/")).status_code, 404)


class TaskListTests(ChatTestCase):
    async def make_list(self):
        from chat.models import Tab, TaskList

        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(
            reverse("chat:document_new", kwargs={"slug": "acme", "kind": "list"}), {"conversation": self.side.public_id, "tab": "1"}
        )
        task_list = await TaskList.objects.select_related("workspace").aget(conversation=self.side)
        self.assertRedirects(response, task_list.get_absolute_url(), fetch_redirect_response=False)
        self.assertTrue(await Tab.objects.filter(kind="list", list=task_list).aexists())
        return task_list

    def act(self, task_list, number, **data):
        url = reverse("chat:task_action", kwargs={"slug": "acme", "doc_id": task_list.public_id, "number": number})
        return self.async_client.post(url, data, **HTMX)

    async def add(self, task_list, title):
        url = reverse("chat:task_new", kwargs={"slug": "acme", "doc_id": task_list.public_id})
        response = await self.async_client.post(url, {"title": title}, **HTMX)
        self.assertEqual(response["HX-Trigger"], "tether:tasks-changed")

    async def test_claim_lease_dependencies_and_done(self):
        from chat.models import Task, TaskEvent

        task_list = await self.make_list()
        await self.add(task_list, "Write the fix")
        await self.add(task_list, "Review the fix")
        self.assertEqual([t async for t in Task.objects.values_list("number", flat=True)], [1, 2])

        # #2 waits on #1, so it's blocked and can't be claimed. #1 can't then wait on #2.
        await self.act(task_list, 2, action="depend", on="1")
        self.assertEqual((await self.act(task_list, 1, action="depend", on="2")).status_code, 400)
        self.assertEqual((await self.act(task_list, 2, action="claim")).status_code, 400)
        page = await self.async_client.get(task_list.get_absolute_url())
        self.assertContains(page, "Waiting on #1")

        # Alice claims #1; Bob (now in #side) can't take it while her lease runs.
        pane = await self.act(task_list, 1, action="claim", minutes="30")
        self.assertContains(pane, "You have it")
        await ConversationMember.objects.acreate(conversation=self.side, member=self.bob_member)
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.act(task_list, 1, action="claim")).status_code, 409)
        self.assertEqual((await self.act(task_list, 1, action="release")).status_code, 400)  # Not his claim.

        # Her lease runs out: the task is free, and Bob claims it.
        await Task.objects.filter(number=1).aupdate(lease_until=timezone.now() - timedelta(seconds=1))
        self.assertContains(await self.act(task_list, 1, action="claim"), "You have it")
        await self.act(task_list, 1, action="complete")
        first = await Task.objects.select_related("done_by").aget(number=1)
        self.assertEqual((first.done_by.display_name, first.claimed_by_id), ("Bob", None))
        self.assertContains(await self.async_client.get(task_list.get_absolute_url() + "?show=ready", headers={"HX-Request": "true", "HX-Target": "tasks"}), "Review the fix")

        kinds = [k async for k in TaskEvent.objects.filter(task=first).values_list("kind", flat=True)]
        self.assertEqual(kinds, ["created", "claimed", "claimed", "completed"])

    async def test_labels_comments_filters_and_access(self):
        task_list = await self.make_list()
        await self.add(task_list, "Triage the crash")
        await self.act(task_list, 1, action="label", label="kind=bug")
        await self.act(task_list, 1, action="label", label="  urgent ")
        reply_url = reverse("chat:task_comment", kwargs={"slug": "acme", "doc_id": task_list.public_id, "number": 1})
        reply = await self.async_client.post(reply_url, {"body": f"Repro: open **settings**, <@{self.alice_member.pk}>"}, **HTMX)
        self.assertContains(reply, "<strong>settings</strong>")
        self.assertContains(reply, "@Alice")  # Mentions resolve.
        self.assertEqual(reply["HX-Trigger"], "tether:tasks-changed")
        pane = await self.async_client.get(reverse("chat:task", kwargs={"slug": "acme", "doc_id": task_list.public_id, "number": 1}), **HTMX)
        self.assertContains(pane, "added the label urgent")
        self.assertContains(pane, "<strong>settings</strong>")
        rows = await self.async_client.get(task_list.get_absolute_url(), headers={"HX-Request": "true", "HX-Target": "tasks"})
        self.assertContains(rows, "1 reply")
        from chat.models import TaskEvent

        event = await TaskEvent.objects.aget(kind="commented")
        await self.act(task_list, 1, action="uncomment", event=event.pk)
        self.assertFalse(await TaskEvent.objects.filter(kind="commented").aexists())
        await self.add(task_list, "Unrelated")
        # Titles are Markdown and can span lines; rows show them without links.
        await self.add(task_list, "Ship **v2**\n- docs at https://example.com\n- changelog")
        from chat.models import Task

        self.assertEqual((await Task.objects.aget(number=3)).title, "Ship **v2**\n- docs at https://example.com\n- changelog")
        listed = (await self.async_client.get(task_list.get_absolute_url(), headers={"HX-Request": "true", "HX-Target": "tasks"})).content.decode()
        self.assertIn("<strong>v2</strong>", listed)
        self.assertNotIn('href="https://example.com"', listed)
        filtered = await self.async_client.get(task_list.get_absolute_url() + "?label=kind%3Dbug", headers={"HX-Request": "true", "HX-Target": "tasks"})
        self.assertContains(filtered, "Triage the crash")
        self.assertNotContains(filtered, "Unrelated")

        await self.async_client.aforce_login(self.bob)  # Can read #side (public) but isn't in it.
        view = await self.async_client.get(task_list.get_absolute_url() + "?task=1")
        self.assertContains(view, "Task #1")
        self.assertNotContains(view, "Add a task")
        self.assertEqual((await self.act(task_list, 1, action="complete")).status_code, 403)

        await self.async_client.aforce_login(self.alice)
        deleted = await self.act(task_list, 3, action="delete")
        self.assertIn("tether:close-pane", deleted["HX-Trigger"])
        files = await self.async_client.get(self.url("conversation_files", self.side) + "?type=list")
        self.assertContains(files, task_list.title)


class TodoTabTests(ChatTestCase):
    async def test_all_tasks_and_the_lists_sidebar(self):
        from chat.models import Task, TaskList

        await self.async_client.aforce_login(self.alice)
        page = await self.async_client.get(self.url("todo"))
        todo = await TaskList.objects.select_related("workspace").aget(is_workspace_list=True)
        self.assertContains(page, "All tasks")
        self.assertContains(page, 'id="todo-panel"')
        delete = reverse("chat:document_delete", kwargs={"slug": "acme", "kind": "list", "doc_id": todo.public_id})
        self.assertEqual((await self.async_client.post(delete)).status_code, 403)  # The workspace's list can't be deleted.

        # Tasks from the workspace's list, a standalone list and a list in #side (Alice is in it).
        await self.async_client.post(reverse("chat:task_new", kwargs={"slug": "acme", "doc_id": todo.public_id}), {"title": "Book the venue"}, **HTMX)
        ops = await TaskList.objects.acreate(workspace=self.workspace, title="Ops")
        sprint = await TaskList.objects.acreate(workspace=self.workspace, conversation=self.side, title="Sprint")
        await Task.objects.acreate(task_list=ops, number=1, title="Rotate keys", claimed_by=self.alice_member, lease_until=timezone.now() + timedelta(hours=1))
        await Task.objects.acreate(task_list=sprint, number=1, title="Ship the beta")
        await Task.objects.acreate(task_list=sprint, number=2, title="Write the notes", done_at=timezone.now())
        tasks = (await self.async_client.get(self.url("todo"), headers={"HX-Request": "true", "HX-Target": "tasks"})).content.decode()
        for title in ("Book the venue", "Rotate keys", "Ship the beta", "Write the notes"):
            self.assertIn(title, tasks)
        self.assertIn("Sprint · #side", tasks)
        self.assertLess(tasks.index("Rotate keys"), tasks.index("Book the venue"))  # In progress, then ready, then done.
        self.assertLess(tasks.index("Book the venue"), tasks.index("Write the notes"))
        self.assertIn(f"?list={ops.public_id}&amp;task=1", tasks)
        mine = (await self.async_client.get(self.url("todo") + "?show=mine", headers={"HX-Request": "true", "HX-Target": "tasks"})).content.decode()
        self.assertIn("Rotate keys", mine)
        self.assertNotIn("Ship the beta", mine)
        pane = await self.async_client.get(self.url("todo") + f"?list={sprint.public_id}&task=1")
        self.assertContains(pane, "Task #1")

        panel = (await self.async_client.get(self.url("todo_panel"), **HTMX)).content.decode()
        self.assertLess(panel.index("All tasks"), panel.index(todo.get_absolute_url()))
        self.assertLess(panel.index(todo.get_absolute_url()), panel.index("Sprint"))  # The workspace's list first.
        for title in ("Ops", "Sprint", "#side"):
            self.assertIn(title, panel)

        # Bob isn't in #side: its list and tasks stay out of his To-do.
        await self.async_client.aforce_login(self.bob)
        self.assertNotIn("Ship the beta", (await self.async_client.get(self.url("todo"), headers={"HX-Request": "true", "HX-Target": "tasks"})).content.decode())
        self.assertNotIn("Sprint", (await self.async_client.get(self.url("todo_panel"), **HTMX)).content.decode())


class EmbedTests(ChatTestCase):
    """Link embeds (chat.embeds). Nothing reaches the network: `resolve` and the transport are fakes."""

    PAGE = b"""<!doctype html><html><head><meta charset="utf-8">
        <title>Fallback title</title>
        <meta property="og:title" content="Rockets &amp; you">
        <meta property="og:description" content="  All about
            rockets.  ">
        <meta property="og:site_name" content="Example">
        <meta property="og:image" content="/card.png">
        </head><body><meta property="og:title" content="Not from the head"></body></html>"""

    def setUp(self):
        import tempfile

        from django.test import override_settings

        self.media = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media.name)
        self.settings_override.enable()
        self.requests = []
        self.routes = {}

    def tearDown(self):
        self.settings_override.disable()
        self.media.cleanup()

    def fake_network(self):
        """Patch DNS (internal.example is private, everything else public) and HTTP (self.routes, by host and path)."""
        import ipaddress
        from unittest import mock

        import httpx

        from chat import embeds

        async def resolve(host, port):
            return [ipaddress.ip_address("10.0.0.5" if host == "internal.example" else "93.184.215.14")]

        def handle(request):
            key = (request.headers["host"], request.url.path)
            self.requests.append((str(request.url.host), *key))
            status, headers, body = self.routes.get(key, (404, {}, b""))
            return httpx.Response(status, headers=headers, content=body)

        patches = [mock.patch.object(embeds, "resolve", resolve), mock.patch.object(embeds, "TRANSPORT", httpx.MockTransport(handle))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_which_links_get_cards(self):
        from django.test import override_settings

        from chat.embeds import embed_urls

        body = (
            "See https://example.com/a#one and https://example.com/a#two, `https://code.example/`, "
            "[docs](https://docs.example/x), http://tether.example/w/acme/canvases/FABCDEFGHIJ/ "
            "https://other.example/w/acme/canvases/FABCDEFGHIJ/ https://b.example https://c.example"
        )
        with override_settings(ALLOWED_HOSTS=["tether.example"]):
            # Tether's own links never are (chat.links); the same path on another host is someone else's site.
            self.assertEqual(embed_urls(body), ["https://example.com/a#one", "https://docs.example/x", "https://other.example/w/acme/canvases/FABCDEFGHIJ/"])

    async def test_only_public_addresses(self):
        import httpx

        from chat.embeds import FetchError, pinned_request

        self.fake_network()
        async with httpx.AsyncClient() as client:
            for url in (
                "http://127.0.0.1/",
                "http://10.1.2.3/",
                "http://169.254.169.254/latest/meta-data/",
                "http://[::1]/",
                "http://[::ffff:127.0.0.1]/",
                "http://internal.example/",
                "https://example.com:8443/",
                "http://user:secret@example.com/",
                "ftp://example.com/",
            ):
                with self.subTest(url=url), self.assertRaises(FetchError):
                    await pinned_request(client, url)
            request = await pinned_request(client, "https://example.com/page?q=1")
        # It connects to the address it checked, with the site's own Host and TLS name.
        self.assertEqual(str(request.url), "https://93.184.215.14/page?q=1")
        self.assertEqual(request.headers["host"], "example.com")
        self.assertEqual(request.extensions["sni_hostname"], "example.com")

    async def test_fetches_a_page_and_shows_its_card(self):
        from chat.embeds import refresh, sync
        from chat.models import Embed, LinkPreview

        self.fake_network()
        self.routes[("example.com", "/rockets")] = (200, {"content-type": "text/html"}, self.PAGE)
        self.routes[("example.com", "/card.png")] = (200, {"content-type": "image/png"}, png(1200, 600))
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(self.url("messages", self.side), {"body": "Read https://example.com/rockets"}, **HTMX)
        message = await Message.objects.alatest("id")
        embed = await Embed.objects.select_related("preview").aget(message=message)
        self.assertEqual(embed.preview.status, LinkPreview.Status.PENDING)  # Off in tests: nothing fetched yet.

        preview = await refresh(embed.preview.pk)
        self.assertEqual(
            (preview.status, preview.title, preview.description, preview.site_name),
            ("ready", "Rockets & you", "All about rockets.", "Example"),
        )
        self.assertEqual((preview.image_width, preview.image_height), (720, 360))
        self.assertTrue(preview.large_image)

        page = await self.async_client.get(self.url("conversation", self.side))
        self.assertContains(page, "Rockets &amp; you")
        self.assertContains(page, 'href="https://example.com/rockets"')
        image_url = reverse("chat:embed_image", kwargs={"slug": "acme", "embed_id": embed.pk})
        self.assertContains(page, image_url)
        image = await self.async_client.get(image_url)
        self.assertEqual((image.status_code, image["Content-Type"]), (200, "image/jpeg"))

        # Only for people who can read the message.
        await Conversation.objects.filter(pk=self.side.pk).aupdate(is_private=True)
        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.get(image_url)).status_code, 404)

        # Editing the link away removes the card; the preview stays for other messages.
        await self.async_client.aforce_login(self.alice)
        await self.async_client.post(reverse("chat:message_edit", kwargs={"slug": "acme", "conversation_id": self.side.public_id, "message_ts": message.ts}), {"body": "never mind"}, **HTMX)
        self.assertFalse(await Embed.objects.filter(message=message).aexists())
        await sync(message, self.side)
        self.assertTrue(await LinkPreview.objects.filter(pk=preview.pk).aexists())

    async def test_redirects_are_checked_too(self):
        from chat.embeds import refresh
        from chat.models import LinkPreview

        self.fake_network()
        self.routes[("example.com", "/go")] = (302, {"location": "http://internal.example/admin"}, b"")
        preview = await LinkPreview.objects.acreate(url_hash="x" * 64, url="https://example.com/go")
        preview = await refresh(preview.pk)
        self.assertEqual(preview.status, LinkPreview.Status.FAILED)
        self.assertEqual([r[1] for r in self.requests], ["example.com"])  # internal.example was never contacted.

    async def test_links_to_images_and_youtube(self):
        import json
        from io import BytesIO

        from PIL import Image

        from chat.embeds import fetch, youtube_id

        for url in ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5", "https://youtu.be/dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ"):
            self.assertEqual(youtube_id(url), "dQw4w9WgXcQ")
        self.assertIsNone(youtube_id("https://www.youtube.com/watch?v=short"))

        self.fake_network()
        jpeg = BytesIO()
        Image.new("RGB", (480, 360), "blue").save(jpeg, "JPEG")
        self.routes[("www.youtube.com", "/oembed")] = (200, {"content-type": "application/json"}, json.dumps({"title": "A song", "author_name": "Someone"}).encode())
        self.routes[("i.ytimg.com", "/vi/dQw4w9WgXcQ/hqdefault.jpg")] = (200, {"content-type": "image/jpeg"}, jpeg.getvalue())
        video = await fetch("https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual((video["kind"], video["title"], video["description"], video["video_id"]), ("video", "A song", "Someone", "dQw4w9WgXcQ"))
        self.assertEqual(video["image"][1:], ("jpg", 480, 360))

        self.routes[("example.com", "/cat.png")] = (200, {"content-type": "image/png"}, png(300, 200))
        image = await fetch("https://example.com/cat.png")
        self.assertEqual((image["kind"], image["title"], image["image"][2:]), ("image", "cat.png", (300, 200)))
        self.routes[("example.com", "/file.zip")] = (200, {"content-type": "application/zip"}, b"PK")
        self.assertIsNone(await fetch("https://example.com/file.zip"))

    async def test_background_fetch_updates_open_pages(self):
        from unittest import mock

        from django.test import override_settings

        from chat import embeds
        from chat.models import LinkPreview

        message = await Message.objects.acreate(conversation=self.side, author=self.alice_member, body="https://example.com/x")
        found = {"kind": "page", "title": "X", "description": "", "site_name": "example.com", "video_id": "", "image": None}
        with hub.subscribe(self.workspace.pk) as queue, override_settings(LINK_PREVIEWS=True), mock.patch.object(embeds, "fetch", mock.AsyncMock(return_value=found)):
            await embeds.sync(message, self.side)
            await embeds._running[embeds.url_hash("https://example.com/x")]
            event = await queue.get()
        self.assertEqual((event.kind, event.message_id, event.origin), ("message.updated", message.pk, None))
        self.assertEqual((await LinkPreview.objects.aget(url="https://example.com/x")).title, "X")

    async def test_author_removes_a_card(self):
        from chat.models import Embed, LinkPreview

        from chat.embeds import url_hash

        await LinkPreview.objects.acreate(
            url_hash=url_hash("https://example.com/x"), url="https://example.com/x", status="ready", title="Example X", site_name="example.com", fetched_at=timezone.now()
        )
        await self.async_client.aforce_login(self.alice)
        sent = await self.async_client.post(self.url("messages", self.side), {"body": "look https://example.com/x"}, **HTMX)
        self.assertContains(sent, "Example X")  # Already fetched: the card shows straight away.
        embed = await Embed.objects.alatest("id")
        remove = reverse("chat:embed_remove", kwargs={"slug": "acme", "embed_id": embed.pk})

        await self.async_client.aforce_login(self.bob)
        self.assertEqual((await self.async_client.post(remove, **HTMX)).status_code, 403)
        page = await self.async_client.get(self.url("conversation", self.side))
        self.assertContains(page, "Example X")
        self.assertNotContains(page, remove)  # Bob doesn't get the ×.

        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.post(remove, **HTMX)
        self.assertNotContains(response, "Example X")
        # It stays removed when the message is edited.
        message = await Message.objects.aget(pk=embed.message_id)
        await self.async_client.post(reverse("chat:message_edit", kwargs={"slug": "acme", "conversation_id": self.side.public_id, "message_ts": message.ts}), {"body": "look again https://example.com/x"}, **HTMX)
        self.assertNotContains(await self.async_client.get(self.url("conversation", self.side)), "Example X")


class LinkCardTests(ChatTestCase):
    """Cards for links to Tether itself (chat.links)."""

    async def post(self, conversation, body, user=None):
        await self.async_client.aforce_login(user or self.alice)
        return await self.async_client.post(self.url("messages", conversation), {"body": body}, **HTMX)

    def link(self, route, **kwargs):
        return "http://testserver" + reverse(route, kwargs={"slug": "acme", **kwargs})

    def permalink(self, message, conversation):
        return self.link("chat:message", conversation_id=conversation.public_id, message_ts=message.ts)

    async def test_message_links(self):
        quoted = await Message.objects.acreate(conversation=self.general, author=self.bob_member, body=f"Ship it, <@{self.alice_member.pk}> **today**")
        reply = await Message.objects.acreate(conversation=self.general, author=self.alice_member, body="On it", parent=quoted)
        thread = self.link("chat:thread", conversation_id=self.general.public_id, message_ts=quoted.ts) + f"?reply={reply.ts}"
        response = await self.post(self.side, f"See {self.permalink(quoted, self.general)} and {thread}")
        html = response.content.decode()
        self.assertEqual(html.count('data-link-card="message"'), 2)
        self.assertIn("Ship it", html)
        self.assertIn("@Alice", html)  # Mentions are resolved in the quote.
        self.assertIn("<strong>today</strong>", html)
        self.assertIn("Posted in #general", html)
        self.assertIn("Thread in #general", html)
        self.assertIn(f"?message={quoted.ts}", html)

        # A private channel's message, linked from a public one: its members see it, nobody else does.
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True)
        await ConversationMember.objects.acreate(conversation=secret, member=self.alice_member)
        hidden = await Message.objects.acreate(conversation=secret, author=self.alice_member, body="The launch code")
        response = await self.post(self.general, self.permalink(hidden, secret))
        self.assertContains(response, "launch code")
        self.assertNotContains(response, "A message in a private conversation")
        await self.async_client.aforce_login(self.bob)
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, "A message in a private conversation")
        self.assertNotContains(page, "launch code")

    async def test_conversation_task_file_and_person_links(self):
        from chat.models import Task, TaskList, Upload

        sprint = await TaskList.objects.acreate(workspace=self.workspace, title="Sprint")
        await Task.objects.acreate(task_list=sprint, number=1, title="Write **the** notes", done_at=timezone.now())
        await Task.objects.acreate(task_list=sprint, number=2, title="Ship the beta")
        upload = await Upload.objects.acreate(workspace=self.workspace, conversation=self.general, file="x/report.pdf", name="report.pdf", content_type="application/pdf", size=2048)
        await Message.objects.acreate(conversation=self.general, author=self.bob_member, body="")
        await Upload.objects.filter(pk=upload.pk).aupdate(message=await Message.objects.alatest("id"))
        await Conversation.objects.filter(pk=self.side.pk).aupdate(topic="Side projects")
        body = " ".join([
            self.link("chat:conversation", conversation_id=self.side.public_id),
            self.link("chat:list", doc_id=sprint.public_id) + "?task=1",
            self.link("chat:task", doc_id=sprint.public_id, number=2),
            self.link("chat:upload", upload_id=upload.pk, name="report.pdf"),
            self.link("workspaces:profile", member_id=self.bob_member.pk),
            self.link("chat:list", doc_id=sprint.public_id),
            "https://elsewhere.example" + reverse("chat:conversation", kwargs={"slug": "acme", "conversation_id": self.general.public_id}),
        ])
        html = (await self.post(self.general, body)).content.decode()
        self.assertIn('text-fg-strong">side', html)
        self.assertIn("Side projects", html)
        self.assertIn("1 member", html)
        self.assertIn("Write the notes", html)
        self.assertIn("#1 in Sprint", html)
        self.assertIn("Done", html)
        self.assertIn("#2 in Sprint", html)
        self.assertIn("report.pdf", html)
        self.assertIn('data-link-card="person"', html)
        self.assertEqual(html.count("data-link-card="), 5)  # The sixth link, the list, is a document card; the last is another site's.
        self.assertIn(sprint.get_absolute_url(), html)

        # A DM linked from a channel shows only to the two people in it.
        dm = await sync_to_async(get_or_create_dm)(self.alice_member, self.bob_member)
        html = (await self.post(self.general, self.link("chat:conversation", conversation_id=dm.public_id))).content.decode()
        self.assertNotIn("A private conversation", html)
        self.assertIn("Direct message", html)
        carol = await sync_to_async(User.objects.create_user)("carol")
        await Member.objects.acreate(workspace=self.workspace, kind=Member.Kind.HUMAN, user=carol, display_name="Carol")
        await self.async_client.aforce_login(carol)
        self.assertContains(await self.async_client.get(self.url("conversation", self.general)), "A private conversation")

    async def test_links_in_code_to_itself_and_other_workspaces_are_left_alone(self):
        from chat.models import Embed

        other = await sync_to_async(create_workspace)(user=self.bob, name="Other")
        await self.post(self.general, "first")
        message = await Message.objects.alatest("id")
        body = f"`{self.permalink(message, self.general)}` http://testserver/w/{other.slug}/people/1/ http://testserver/w/acme/todo/"
        html = (await self.post(self.general, body)).content.decode()
        self.assertNotIn("data-link-card=", html)
        self.assertFalse(await Embed.objects.aexists())  # Tether's own links are never fetched.


class ChannelMentionTests(ChatTestCase):
    """`#channel` in messages: <#C…> from the composer, and plain #name (chat.markdown, chat.links.load_channels)."""

    async def test_renders_channel_links(self):
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True)
        await ConversationMember.objects.acreate(conversation=secret, member=self.alice_member)
        await self.async_client.aforce_login(self.alice)
        body = f"See <#{self.side.public_id}> and #general, not `#side` or C#side; <#{secret.public_id}> #secret #nope"
        html = (await self.async_client.post(self.url("messages", self.general), {"body": body}, **HTMX)).content.decode()
        side_url = reverse("chat:conversation", kwargs={"slug": "acme", "conversation_id": self.side.public_id})
        self.assertIn(f'<a href="{side_url}" class="mention mention-channel" data-channel="{self.side.public_id}">#side</a>', html)
        self.assertIn(f'data-channel="{self.general.public_id}">#general</a>', html)
        self.assertIn("<code>#side</code>", html)
        self.assertIn("C#side", html)
        # Alice is in #secret, so she sees its name everywhere; Bob isn't, so he never does.
        # Private channels show a lock where the "#" would be.
        self.assertRegex(html, rf'data-channel="{secret.public_id}"><svg [^>]*aria-label="Private channel">.*?</svg>secret</a>')
        self.assertEqual(html.count("</svg>secret</a>"), 2)
        self.assertIn(" #nope", html)
        await self.async_client.aforce_login(self.bob)
        page = (await self.async_client.get(self.url("conversation", self.general))).content.decode()
        self.assertIn("</svg>private-channel</span>", page)
        self.assertIn(" #secret #nope", page)  # Plain text stays text.
        self.assertNotIn("secret</a>", page)
        await self.async_client.aforce_login(self.alice)
        # Inside it, it is.
        html = (await self.async_client.post(self.url("messages", secret), {"body": f"<#{secret.public_id}> #secret"}, **HTMX)).content.decode()
        self.assertEqual(html.count("</svg>secret</a>"), 2)

        # Live updates render it the same way, and renames follow (it's stored by id).
        await Conversation.objects.filter(pk=self.side.pk).aupdate(name="side-projects")
        page = await self.async_client.get(self.url("conversation", self.general))
        self.assertContains(page, ">#side-projects</a>")

    async def test_suggestions(self):
        secret = await Conversation.objects.acreate(workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True)
        await ConversationMember.objects.acreate(conversation=secret, member=self.alice_member)
        url = reverse("chat:channel_candidates", kwargs={"slug": "acme"})
        await self.async_client.aforce_login(self.alice)
        names = [c["name"] for c in (await self.async_client.get(url)).json()]
        self.assertEqual(names, ["general", "secret", "side"])
        await self.async_client.aforce_login(self.bob)
        self.assertEqual([c["name"] for c in (await self.async_client.get(url)).json()], ["general", "side"])
