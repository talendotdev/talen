"""chat.events: the durable log behind every change, and what the hub hears."""

import asyncio
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, TransactionTestCase

from chat import events
from chat.live import hub
from chat.models import Conversation, ConversationMember, EventLog
from chat.services import messages
from chat.tests import ChatTestCase
from workspaces.models import Member
from workspaces.services import create_workspace

User = get_user_model()


class EmitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", password="password")
        cls.workspace = create_workspace(user=cls.alice, name="Acme")
        cls.member = cls.workspace.members.get()
        cls.general = Conversation.objects.get(workspace=cls.workspace, name="general")

    async def test_emit_writes_a_row_and_publishes_it_with_its_id(self):
        with hub.subscribe(self.workspace.pk) as queue:
            row_id = await events.emit(
                self.workspace.pk,
                "message.created",
                conversation_id=self.general.pk,
                message_id=12,
                origin="page-1",
                parent_id=3,
                activity_for=frozenset({9, 4}),
                audience=frozenset({4}),
                payload={"x": 1},
                actor_id=self.member.pk,
            )
            event = await asyncio.wait_for(queue.get(), 1)
        row = await EventLog.objects.aget(pk=row_id)
        self.assertEqual(
            (row.workspace_id, row.kind, row.conversation_id, row.message_id, row.parent_id, row.actor_id, row.origin),
            (self.workspace.pk, "message.created", self.general.pk, 12, 3, self.member.pk, "page-1"),
        )
        self.assertEqual((row.audience, row.activity_for, row.payload), ([4], [4, 9], {"x": 1}))
        self.assertEqual(event.log_id, row_id)
        self.assertEqual((event.kind, event.conversation_id, event.message_id, event.origin, event.parent_id), ("message.created", self.general.pk, 12, "page-1", 3))
        self.assertEqual((event.activity_for, event.audience, event.actor_id, event.payload), (frozenset({4, 9}), frozenset({4}), self.member.pk, {"x": 1}))

    async def test_ids_increase_and_defaults_are_empty(self):
        first = await events.emit(self.workspace.pk, "tabs.changed")
        second = await events.emit(self.workspace.pk, "tabs.changed")
        self.assertLess(first, second)
        row = await EventLog.objects.aget(pk=first)
        self.assertEqual((row.conversation_id, row.message_id, row.actor_id, row.origin, row.audience, row.payload), (None, None, None, "", [], {}))

    async def test_a_failing_log_still_reaches_the_hub(self):
        with hub.subscribe(self.workspace.pk) as queue, mock.patch("chat.events.EventLog.objects.acreate", side_effect=RuntimeError("down")), self.assertLogs("tether.events", "ERROR"):
            self.assertIsNone(await events.emit(self.workspace.pk, "message.created", conversation_id=1, message_id=2))
            event = await asyncio.wait_for(queue.get(), 1)
        self.assertEqual((event.kind, event.log_id), ("message.created", None))

    async def test_services_log_who_did_it(self):
        conversation = await Conversation.objects.select_related("workspace").aget(pk=self.general.pk)
        message = await messages.send_message(actor=self.member, conversation=conversation, body="hello", origin="page-7")
        row = await EventLog.objects.aget(kind="message.created", message_id=message.pk)
        self.assertEqual((row.actor_id, row.origin, row.conversation_id), (self.member.pk, "page-7", self.general.pk))

    def test_sync_emit_publishes_only_after_the_transaction_commits(self):
        published = []

        with mock.patch("chat.events.hub.publish", side_effect=lambda ws, event: published.append(event)):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                with transaction.atomic():
                    row_id = events.emit_sync(self.workspace.pk, "message.updated", conversation_id=1, message_id=5)
                    self.assertEqual(published, [])  # The row exists inside the transaction; nobody's told yet.
                    self.assertTrue(EventLog.objects.filter(pk=row_id).exists())
            self.assertEqual(published, [])
            self.assertEqual(len(callbacks), 1)
            callbacks[0]()
        self.assertEqual([(e.kind, e.log_id) for e in published], [("message.updated", row_id)])

    def test_a_failed_insert_in_sync_emit_leaves_the_transaction_usable(self):
        with transaction.atomic():
            with mock.patch("chat.events.EventLog.objects.create", side_effect=IntegrityError("boom")), self.assertLogs("tether.events", "ERROR"):
                self.assertIsNone(events.emit_sync(self.workspace.pk, "tabs.changed"))
            self.assertTrue(Member.objects.filter(pk=self.member.pk).exists())  # Not "transaction aborted".


class RollbackTests(TransactionTestCase):
    def test_a_rolled_back_transaction_announces_nothing(self):
        user = User.objects.create_user("zed", password="password")
        workspace = create_workspace(user=user, name="Zed")
        published = []
        with mock.patch("chat.events.hub.publish", side_effect=lambda ws, event: published.append(event)):
            try:
                with transaction.atomic():
                    events.emit_sync(workspace.pk, "message.updated", conversation_id=1, message_id=5)
                    raise RuntimeError("roll back")
            except RuntimeError:
                pass
            self.assertEqual(published, [])
            self.assertFalse(EventLog.objects.filter(workspace=workspace).exists())
            with transaction.atomic():
                events.emit_sync(workspace.pk, "message.updated", conversation_id=1, message_id=5)
            self.assertEqual(len(published), 1)  # Committed: now it's announced, and its row is visible.
            self.assertTrue(EventLog.objects.filter(workspace=workspace, pk=published[0].log_id).exists())


class SignalTests(TestCase):
    async def test_signals_are_not_logged(self):
        with hub.subscribe(1) as queue:
            events.signal(1, "token.revoked", audience=frozenset({5}), payload={"token": 2})
            event = await asyncio.wait_for(queue.get(), 1)
        self.assertEqual((event.kind, event.audience, event.log_id), ("token.revoked", frozenset({5}), None))
        self.assertFalse(await EventLog.objects.filter(kind="token.revoked").aexists())


class BrowserCompatibilityTests(ChatTestCase):
    """Pages only act on the kinds they know; everything agents get must pass them by."""

    async def open_stream(self):
        await self.async_client.aforce_login(self.alice)
        response = await self.async_client.get(self.url("events"), {"open": self.general.public_id, "client": "page-1"})
        stream = aiter(response.streaming_content)
        self.assertEqual(await anext(stream), b": connected\n\n")
        return stream

    async def test_agent_only_kinds_and_logged_messages_reach_the_page_as_before(self):
        stream = await self.open_stream()
        for kind in ("task.updated", "member.joined", "conversation.updated", "document.deleted", "file.shared", "token.revoked"):
            await events.emit(self.workspace.pk, kind, conversation_id=self.general.pk, message_id=0)
        conversation = await Conversation.objects.select_related("workspace").aget(pk=self.general.pk)
        await ConversationMember.objects.acreate(conversation=conversation, member=self.bob_member)
        await messages.send_message(actor=self.bob_member, conversation=conversation, body="through the log", origin="other-page")
        chunk = (await asyncio.wait_for(anext(stream), 2)).decode()
        self.assertTrue(chunk.startswith("event: oob\n"))
        self.assertIn("through the log", chunk)
