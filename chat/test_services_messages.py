"""
The message and channel services (chat.services.messages, chat.services.channels), called
directly, without a request: the checks the HTML views and the agent API both rely on.
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase

from chat.models import GENERAL_CHANNEL, Activity, Conversation, ConversationMember, Message, Reaction
from chat.services import channels, get_or_create_dm, messages
from chat.services.errors import Conflict, Forbidden, Invalid, NotFound
from workspaces.models import Member
from workspaces.services import create_workspace

User = get_user_model()


class ServiceTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", first_name="Alice")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.admin = cls.workspace.members.get(user=cls.alice)
        cls.bob = Member.objects.create(
            workspace=cls.workspace, kind=Member.Kind.HUMAN, user=User.objects.create_user("bob"), display_name="Bob"
        )
        cls.scout = Member.objects.create(workspace=cls.workspace, kind=Member.Kind.AGENT, display_name="Scout")
        cls.general = Conversation.objects.select_related("workspace").get(workspace=cls.workspace, name=GENERAL_CHANNEL)
        for member in (cls.bob, cls.scout):
            ConversationMember.objects.get_or_create(conversation=cls.general, member=member)
        cls.secret = Conversation.objects.create(
            workspace=cls.workspace, kind=Conversation.Kind.CHANNEL, name="secret", is_private=True, created_by=cls.admin
        )
        ConversationMember.objects.create(conversation=cls.secret, member=cls.admin)

    async def send(self, body="hello", actor=None, conversation=None, **kwargs) -> Message:
        return await messages.send_message(
            actor=actor or self.bob, conversation=conversation or self.general, body=body, **kwargs
        )


class SendMessageTests(ServiceTestCase):
    async def test_creates_message_and_announces_it_with_the_origin(self):
        with mock.patch("chat.services.messages.emit") as emit:
            message = await self.send("hi there", origin="page-1")
        self.assertEqual(message.body, "hi there")
        self.assertEqual(message.conversation, self.general)
        (workspace_id, kind), kwargs = emit.call_args.args, emit.call_args.kwargs
        self.assertEqual((workspace_id, kind), (self.workspace.pk, "message.created"))
        self.assertEqual(kwargs["origin"], "page-1")
        self.assertEqual(kwargs["message_id"], message.pk)
        self.assertIsNone(kwargs["parent_id"])

    async def test_records_activity_for_mentions(self):
        await self.send(f"<@{self.admin.pk}> look")
        self.assertTrue(await Activity.objects.filter(recipient=self.admin, kind=Activity.Kind.MENTION).aexists())

    async def test_empty_message_is_invalid(self):
        with self.assertRaises(Invalid) as caught:
            await self.send("   ")
        self.assertEqual(caught.exception.code, "empty")

    async def test_too_long_is_invalid(self):
        with self.assertRaises(Invalid):
            await self.send("x" * (messages.MAX_BODY + 1))

    async def test_non_member_cannot_post(self):
        with self.assertRaises(Forbidden) as caught:
            await self.send(actor=self.bob, conversation=self.secret)
        self.assertEqual(caught.exception.code, "not_member")

    async def test_archived_channel_is_read_only(self):
        await channels.set_archived(actor=self.admin, channel=self.secret, archived=True)
        with self.assertRaises(Forbidden) as caught:
            await self.send(actor=self.admin, conversation=self.secret)
        self.assertEqual(caught.exception.code, "archived")

    async def test_unknown_upload_is_invalid(self):
        with self.assertRaises(Invalid) as caught:
            await self.send("with file", upload_ids=[999999])
        self.assertEqual(caught.exception.code, "bad_upload")


class ThreadTests(ServiceTestCase):
    async def test_reply_sets_parent_and_announces_it(self):
        parent = await self.send("parent")
        with mock.patch("chat.services.messages.emit") as emit:
            reply = await self.send("reply", actor=self.admin, parent=parent)
        self.assertEqual(reply.parent_id, parent.pk)
        self.assertEqual(emit.call_args.kwargs["parent_id"], parent.pk)
        # The parent's author hears about it.
        self.assertIn(self.bob.pk, emit.call_args.kwargs["activity_for"])

    async def test_threads_are_one_level_deep(self):
        parent = await self.send("parent")
        reply = await self.send("reply", parent=parent)
        with self.assertRaises(Invalid) as caught:
            await self.send("nested", parent=reply)
        self.assertEqual(caught.exception.code, "thread_depth")

    async def test_cannot_reply_to_a_deleted_message(self):
        parent = await self.send("parent")
        await self.send("reply", parent=parent)
        await messages.delete_message(actor=self.bob, message=parent)
        parent = await Message.objects.select_related("conversation__workspace").aget(pk=parent.pk)
        with self.assertRaises(Forbidden):
            await self.send("late", parent=parent)

    async def test_parent_must_be_in_the_same_conversation(self):
        other = await Conversation.objects.acreate(workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="other")
        await ConversationMember.objects.acreate(conversation=other, member=self.bob)
        parent = await self.send("parent", conversation=other)
        with self.assertRaises(Invalid):
            await self.send("reply", parent=parent)


class EditDeleteTests(ServiceTestCase):
    async def test_only_the_author_edits(self):
        message = await self.send("original")
        with self.assertRaises(Forbidden):
            await messages.edit_message(actor=self.admin, message=message, body="hijacked")
        await messages.edit_message(actor=self.bob, message=message, body="fixed", origin="p")
        await message.arefresh_from_db()
        self.assertEqual(message.body, "fixed")
        self.assertIsNotNone(message.edited_at)

    async def test_edit_to_empty_is_invalid(self):
        message = await self.send("original")
        with self.assertRaises(Invalid):
            await messages.edit_message(actor=self.bob, message=message, body=" ")

    async def test_unchanged_edit_announces_nothing(self):
        message = await self.send("same")
        with mock.patch("chat.services.messages.emit") as emit:
            await messages.edit_message(actor=self.bob, message=message, body="same")
        emit.assert_not_called()

    async def test_admin_can_delete_others_messages_but_members_cannot(self):
        message = await self.send("mine", actor=self.bob)
        with self.assertRaises(Forbidden):
            await messages.delete_message(actor=self.scout, message=message)
        self.assertFalse(await messages.delete_message(actor=self.admin, message=message))
        self.assertFalse(await Message.objects.filter(pk=message.pk).aexists())

    async def test_message_with_replies_leaves_a_placeholder(self):
        parent = await self.send("parent")
        await self.send("reply", parent=parent)
        with mock.patch("chat.services.messages.emit") as emit:
            placeholder = await messages.delete_message(actor=self.bob, message=parent, origin="p")
        self.assertTrue(placeholder)
        self.assertEqual(emit.call_args.args[1], "message.updated")
        await parent.arefresh_from_db()
        self.assertEqual(parent.body, "")
        self.assertIsNotNone(parent.deleted_at)

    async def test_cannot_edit_or_delete_in_an_archived_channel(self):
        message = await self.send("old", actor=self.admin, conversation=self.secret)
        await channels.set_archived(actor=self.admin, channel=self.secret, archived=True)
        message = await Message.objects.select_related("conversation__workspace").aget(pk=message.pk)
        with self.assertRaises(Forbidden):
            await messages.edit_message(actor=self.admin, message=message, body="new")
        with self.assertRaises(Forbidden):
            await messages.delete_message(actor=self.admin, message=message)


class ReactionTests(ServiceTestCase):
    async def test_adding_twice_is_fine_and_reports_the_change(self):
        message = await self.send("react to me", actor=self.admin)
        with mock.patch("chat.services.messages.emit") as emit:
            first = await messages.add_reaction(actor=self.bob, message=message, emoji="👍", origin="p")
            second = await messages.add_reaction(actor=self.bob, message=message, emoji="👍", origin="p")
        self.assertEqual((first, second), (True, False))
        self.assertEqual(await Reaction.objects.filter(message=message).acount(), 1)
        self.assertEqual(emit.call_count, 1)
        self.assertEqual(emit.call_args.kwargs["origin"], "p")
        self.assertEqual(emit.call_args.kwargs["activity_for"], frozenset({self.admin.pk}))

    async def test_removing_is_idempotent(self):
        message = await self.send("react to me", actor=self.admin)
        await messages.add_reaction(actor=self.bob, message=message, emoji="👍")
        self.assertTrue(await messages.remove_reaction(actor=self.bob, message=message, emoji="👍"))
        self.assertFalse(await messages.remove_reaction(actor=self.bob, message=message, emoji="👍"))
        self.assertFalse(await Activity.objects.filter(kind=Activity.Kind.REACTION).aexists())

    async def test_toggle_flips_and_returns_whether_you_have_it(self):
        message = await self.send("toggle")
        self.assertTrue(await messages.toggle_reaction(actor=self.admin, message=message, emoji="🎉"))
        self.assertFalse(await messages.toggle_reaction(actor=self.admin, message=message, emoji="🎉"))

    async def test_refusals(self):
        message = await self.send("secret", actor=self.admin, conversation=self.secret)
        with self.assertRaises(Forbidden):  # Bob isn't in the channel.
            await messages.add_reaction(actor=self.bob, message=message, emoji="👍")
        with self.assertRaises(Invalid):
            await messages.add_reaction(actor=self.admin, message=message, emoji="not an emoji")
        await messages.delete_message(actor=self.admin, message=message)  # No replies: gone, but...
        general_message = await self.send("x", actor=self.admin)
        await self.send("reply", parent=general_message)
        await messages.delete_message(actor=self.admin, message=general_message)
        general_message = await Message.objects.select_related("conversation__workspace").aget(pk=general_message.pk)
        with self.assertRaises(Forbidden):  # A placeholder can't be reacted to.
            await messages.add_reaction(actor=self.bob, message=general_message, emoji="👍")


class ReadingTests(ServiceTestCase):
    async def test_mark_read_reads_the_conversation_and_its_mentions(self):
        await self.send(f"<@{self.admin.pk}> ping")
        await messages.mark_read(self.admin, self.general)
        self.assertFalse(await Activity.objects.filter(recipient=self.admin, read_at=None).aexists())

    async def test_activity_read_is_scoped_to_the_recipient(self):
        await self.send(f"<@{self.admin.pk}> ping")
        activity = await Activity.objects.aget(recipient=self.admin)
        with self.assertRaises(NotFound):
            await messages.mark_activity_read(self.bob, activity.pk)
        read = await messages.mark_activity_read(self.admin, activity.pk)
        self.assertIsNotNone(read.read_at)
        await self.send(f"<@{self.admin.pk}> again")
        self.assertEqual(await messages.mark_all_activity_read(self.admin), 1)


class LookupTests(ServiceTestCase):
    async def test_private_channel_is_not_found_for_outsiders(self):
        with self.assertRaises(NotFound):
            await channels.get_readable_conversation(self.bob, self.secret.public_id)
        found = await channels.get_readable_conversation(self.admin, self.secret.public_id)
        self.assertTrue(found.is_member)

    async def test_admins_read_private_channels_they_have_not_joined(self):
        other = await Conversation.objects.acreate(
            workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="hidden", is_private=True
        )
        found = await channels.get_readable_conversation(self.admin, other.public_id)
        self.assertFalse(found.is_member)

    async def test_someone_elses_dm_is_not_found(self):
        dm = await channels.open_dm(self.bob, self.scout)
        with self.assertRaises(NotFound):
            await channels.get_readable_conversation(self.admin, dm.public_id)
        mine = await channels.get_readable_conversation(self.bob, dm.public_id)
        self.assertEqual(mine.partner, self.scout)

    async def test_unknown_conversation_and_message(self):
        with self.assertRaises(NotFound):
            await channels.get_readable_conversation(self.admin, "nope")
        with self.assertRaises(NotFound):
            await channels.get_message(self.general, "0.0")
        parent = await self.send("p")
        reply = await self.send("r", parent=parent)
        self.assertEqual((await channels.get_message(self.general, reply.ts)).pk, reply.pk)
        with self.assertRaises(NotFound):
            await channels.get_message(self.general, reply.ts, top_level_only=True)


class ChannelTests(ServiceTestCase):
    async def test_new_channel_with_members_and_validation(self):
        with mock.patch("chat.services.channels.emit") as emit:
            channel = await channels.new_channel(
                actor=self.admin, name=" #Plan Budget ", member_ids=[self.bob.pk], origin="p"
            )
        self.assertEqual(channel.name, "plan-budget")
        self.assertEqual(await channel.memberships.acount(), 2)
        self.assertEqual(emit.call_args.args[1], "conversation.created")
        self.assertEqual(emit.call_args.kwargs["origin"], "p")
        with self.assertRaises(Conflict) as caught:
            await channels.new_channel(actor=self.bob, name="plan-budget")
        self.assertEqual(caught.exception.code, "name_taken")
        with self.assertRaises(Invalid):
            await channels.new_channel(actor=self.bob, name="!!!")
        with self.assertRaises(Invalid):
            await channels.new_channel(actor=self.bob, name="ok", member_ids=[999999])

    async def test_update_needs_creator_or_admin_and_general_keeps_its_name(self):
        channel = await channels.new_channel(actor=self.bob, name="mine")
        with self.assertRaises(Forbidden):
            await channels.update_channel(actor=self.scout, channel=channel, topic="no")
        await channels.update_channel(actor=self.bob, channel=channel, topic="yes", name="renamed")
        await channel.arefresh_from_db()
        self.assertEqual((channel.name, channel.topic), ("renamed", "yes"))
        with self.assertRaises(Forbidden):
            await channels.update_channel(actor=self.admin, channel=self.general, name="lobby")
        with self.assertRaises(Conflict):
            await channels.update_channel(actor=self.bob, channel=channel, name="secret")

    async def test_join_leave_rules(self):
        side = await channels.new_channel(actor=self.admin, name="side")
        self.assertTrue(await channels.join_channel(actor=self.bob, channel=side))
        self.assertFalse(await channels.join_channel(actor=self.bob, channel=side))
        self.assertTrue(await channels.leave_channel(actor=self.bob, channel=side))
        with self.assertRaises(Forbidden) as caught:
            await channels.leave_channel(actor=self.bob, channel=self.general)
        self.assertEqual(caught.exception.code, "cannot_leave")
        with self.assertRaises(Forbidden) as caught:
            await channels.leave_channel(actor=self.admin, channel=self.secret)
        self.assertEqual(caught.exception.code, "last_member")

    async def test_members_cannot_join_private_channels_but_admins_can(self):
        with self.assertRaises(Forbidden):
            await channels.join_channel(actor=self.bob, channel=self.secret)
        hidden = await Conversation.objects.acreate(
            workspace=self.workspace, kind=Conversation.Kind.CHANNEL, name="hidden", is_private=True
        )
        self.assertTrue(await channels.join_channel(actor=self.admin, channel=hidden))

    async def test_add_and_remove_members(self):
        with self.assertRaises(Forbidden):  # Bob isn't in #secret.
            await channels.add_members(actor=self.bob, channel=self.secret, member_ids=[self.scout.pk])
        added = await channels.add_members(actor=self.admin, channel=self.secret, member_ids=[self.bob.pk])
        self.assertEqual(added, [self.bob])
        self.assertEqual(await channels.add_members(actor=self.admin, channel=self.secret, member_ids=[self.bob.pk]), [])
        with self.assertRaises(Invalid):
            await channels.remove_member(actor=self.admin, channel=self.secret, member_id=self.admin.pk)
        with self.assertRaises(Forbidden):
            await channels.remove_member(actor=self.bob, channel=self.secret, member_id=self.admin.pk)
        self.assertTrue(await channels.remove_member(actor=self.admin, channel=self.secret, member_id=self.bob.pk))

    async def test_privacy_archive_delete(self):
        channel = await channels.new_channel(actor=self.bob, name="doomed")
        with self.assertRaises(Forbidden):
            await channels.set_archived(actor=self.scout, channel=channel, archived=True)
        await channels.set_privacy(actor=self.bob, channel=channel, private=True)
        await channels.set_archived(actor=self.bob, channel=channel, archived=True)
        self.assertTrue(channel.is_private and channel.archived_at)
        await channels.set_archived(actor=self.bob, channel=channel, archived=False)
        with self.assertRaises(Forbidden):
            await channels.delete_channel(actor=self.scout, channel=channel)
        await channels.delete_channel(actor=self.bob, channel=channel)
        self.assertFalse(await Conversation.objects.filter(pk=channel.pk).aexists())

    async def test_notify_levels(self):
        await channels.set_notify(member=self.bob, conversation=self.general, level="mute")
        membership = await ConversationMember.objects.aget(conversation=self.general, member=self.bob)
        self.assertEqual(membership.notify, "mute")
        with self.assertRaises(Invalid):
            await channels.set_notify(member=self.bob, conversation=self.general, level="loud")
        with self.assertRaises(Forbidden):
            await channels.set_notify(member=self.bob, conversation=self.secret, level="all")

    async def test_open_dm_is_stable_and_stays_in_the_workspace(self):
        dm = await channels.open_dm(self.bob, self.scout)
        self.assertEqual((await channels.open_dm(self.scout, self.bob)).pk, dm.pk)
        self.assertEqual(dm.pk, (await sync_get_dm(self.bob, self.scout)).pk)
        outsider = await Member.objects.acreate(
            workspace=await create_workspace_async("Other"), kind=Member.Kind.AGENT, display_name="Elsewhere"
        )
        with self.assertRaises(Invalid):
            await channels.open_dm(self.bob, outsider)


class ClientMessageIdTests(ServiceTestCase):
    async def test_a_retry_returns_the_original_without_side_effects(self):
        first = await self.send(f"<@{self.admin.pk}> once", client_msg_id="abc")
        with mock.patch("chat.services.messages.emit") as emit:
            again = await self.send(f"<@{self.admin.pk}> once", client_msg_id="abc")
        self.assertEqual(again.pk, first.pk)
        emit.assert_not_called()
        self.assertEqual(await Message.objects.filter(conversation=self.general, body__contains="once").acount(), 1)
        self.assertEqual(await Activity.objects.filter(recipient=self.admin).acount(), 1)

    async def test_the_id_is_per_author_and_conversation(self):
        first = await self.send("hi", client_msg_id="abc")
        other_author = await self.send("hi", actor=self.scout, client_msg_id="abc")
        await ConversationMember.objects.acreate(conversation=self.secret, member=self.bob)
        other_conversation = await self.send("hi", conversation=self.secret, client_msg_id="abc")
        self.assertEqual(len({first.pk, other_author.pk, other_conversation.pk}), 3)
        # Without one, every send is a new message.
        self.assertNotEqual((await self.send("hi")).pk, (await self.send("hi")).pk)

    async def test_a_retry_that_races_the_first_send_gets_its_message(self):
        winner = await self.send("first", client_msg_id="race")
        # The lookup misses (the other request hadn't committed yet); the insert then hits the constraint.
        with mock.patch("chat.services.messages._sent_before", return_value=None):
            loser = await self.send("first", client_msg_id="race")
        self.assertEqual(loser.pk, winner.pk)
        self.assertEqual(loser.conversation, self.general)
        self.assertEqual(loser.author, self.bob)
        self.assertEqual(await Message.objects.filter(client_msg_id="race").acount(), 1)

    async def test_a_retry_in_a_thread_and_bad_ids(self):
        parent = await self.send("parent")
        reply = await self.send("reply", parent=parent, client_msg_id="r1")
        again = await self.send("reply", parent=parent, client_msg_id="r1")
        self.assertEqual((again.pk, again.parent_id), (reply.pk, parent.pk))
        with self.assertRaises(Invalid):
            await self.send("x", client_msg_id="c" * 65)

    async def test_a_retry_still_needs_permission(self):
        await self.send("hi", client_msg_id="abc")
        await ConversationMember.objects.filter(conversation=self.general, member=self.bob).adelete()
        with self.assertRaises(Forbidden):
            await self.send("hi", client_msg_id="abc")


class ReadUntilTests(ServiceTestCase):
    async def test_moves_the_marker_forward_only(self):
        first, second = await self.send("one", actor=self.scout), await self.send("two", actor=self.scout)
        await messages.mark_read_until(self.bob, self.general, first)
        membership = await ConversationMember.objects.aget(conversation=self.general, member=self.bob)
        self.assertEqual(membership.last_read_at, first.created_at)
        await messages.mark_read_until(self.bob, self.general, second)
        await messages.mark_read_until(self.bob, self.general, first)
        await membership.arefresh_from_db()
        self.assertEqual(membership.last_read_at, second.created_at)


async def sync_get_dm(a, b):
    from asgiref.sync import sync_to_async

    return await sync_to_async(get_or_create_dm)(a, b)


async def create_workspace_async(name):
    from asgiref.sync import sync_to_async

    user = await sync_to_async(User.objects.create_user)(f"owner-{name}")
    return await sync_to_async(create_workspace)(user=user, name=name)
