from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from chat.display import decorate
from chat.models import GENERAL_CHANNEL, Conversation, ConversationMember, Message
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
        self.assertContains(response, "Welcome to #general")
        self.assertContains(response, "Hello &lt;b&gt;world&lt;/b&gt;")
        self.assertContains(response, self.url("conversation", self.side))  # Sidebar lists joined channels.
        self.assertContains(response, "Message #general")

    async def test_outsiders_get_404(self):
        outsider = await User.objects.acreate(username="eve")
        await self.async_client.aforce_login(outsider)
        response = await self.async_client.get(self.url("conversation", self.general))
        self.assertEqual(response.status_code, 404)

    async def test_dms_are_private_to_participants(self):
        dm = await Conversation.objects.acreate(workspace=self.workspace, kind=Conversation.Kind.DM)
        await ConversationMember.objects.acreate(conversation=dm, member=self.alice_member)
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
        self.assertContains(response, "line one<br>line &lt;two&gt;")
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
        self.assertNotContains(response, "Welcome to #general")

        response = await self.async_client.get(
            self.url("messages", self.general), {"before": all_ids[-2 * PAGE_SIZE]}, **HTMX
        )
        self.assertEqual(self.ids(response), all_ids[:10])
        self.assertContains(response, "Welcome to #general")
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
            self.url("channel_new"), {"name": "  #Release Planning ", "topic": "Ship it"}, **HTMX
        )
        channel = await Conversation.objects.aget(workspace=self.workspace, name="release-planning")
        self.assertEqual(response["HX-Redirect"], self.url("conversation", channel))
        self.assertEqual(channel.topic, "Ship it")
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
        dm = Conversation.objects.create(workspace=self.workspace, kind=Conversation.Kind.DM)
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
