import asyncio
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from chat import scheduler
from chat.models import EventLog, Task, TaskList
from chat.services import tasks as service
from workspaces.models import Member
from workspaces.services import create_workspace

User = get_user_model()


class SchedulerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("alice", password="password")
        cls.workspace = create_workspace(user=cls.user, name="Acme")
        cls.alice = cls.workspace.members.get()
        cls.bob = Member.objects.create(workspace=cls.workspace, kind="agent", display_name="Bot")
        cls.task_list = TaskList.objects.create(workspace=cls.workspace, title="L", created_by=cls.alice, updated_by=cls.alice)
        cls.task_list.workspace = cls.workspace

    async def claimed(self, number=1, minutes=30, who=None):
        task = await Task.objects.acreate(task_list=self.task_list, number=number, title=f"t{number}", created_by=self.alice)
        await service.claim_task(actor=who or self.bob, task_list=self.task_list.public_id, number=number, minutes=minutes)
        return await Task.objects.aget(pk=task.pk)

    def emitted(self):
        return mock.patch("chat.events.emit")

    async def test_warns_once_then_expires_once(self):
        task = await self.claimed()
        now = timezone.now()
        with self.emitted() as emit:
            self.assertEqual(await scheduler.tick(now), {"warned": 0, "expired": 0})  # 30 minutes left.
            soon = task.lease_until - timedelta(minutes=4)
            self.assertEqual(await scheduler.tick(soon), {"warned": 1, "expired": 0})
            self.assertEqual(await scheduler.tick(soon + timedelta(minutes=1)), {"warned": 0, "expired": 0})
            self.assertEqual(emit.call_count, 1)
            args, kwargs = emit.call_args
            self.assertEqual(args, (self.workspace.pk, "task.lease_expiring"))
            self.assertEqual(kwargs["audience"], frozenset({self.bob.pk}))
            self.assertIsNone(kwargs["actor_id"])
            self.assertEqual(kwargs["conversation_id"], 0)
            payload = kwargs["payload"]
            self.assertEqual((payload["list"], payload["number"]), (self.task_list.public_id, 1))
            self.assertEqual(payload["lease_until"], task.lease_until.isoformat())
            self.assertEqual(payload["renew_url"], f"/api/v1/lists/{self.task_list.public_id}/tasks/1/renew")
            late = task.lease_until + timedelta(seconds=1)
            self.assertEqual(await scheduler.tick(late), {"warned": 0, "expired": 1})
            self.assertEqual(await scheduler.tick(late + timedelta(hours=1)), {"warned": 0, "expired": 0})
            self.assertEqual([c.args[1] for c in emit.call_args_list], ["task.lease_expiring", "task.lease_expired"])

    async def test_missed_warning_still_expires(self):
        task = await self.claimed()
        with self.emitted() as emit:
            self.assertEqual(await scheduler.tick(task.lease_until + timedelta(minutes=1)), {"warned": 0, "expired": 1})
            self.assertEqual([c.args[1] for c in emit.call_args_list], ["task.lease_expired"])

    async def test_renew_resets_both(self):
        task = await self.claimed()
        with self.emitted() as emit:
            await scheduler.tick(task.lease_until - timedelta(minutes=2))
            await scheduler.tick(task.lease_until + timedelta(seconds=1))
            self.assertEqual(emit.call_count, 2)
            # Claiming again (the lease had lapsed) starts a new lease with a fresh warning and expiry.
            await service.claim_task(actor=self.bob, task_list=self.task_list.public_id, number=1, minutes=30)
            fresh = await Task.objects.aget(pk=task.pk)
            self.assertIsNone(fresh.lease_warned_at)
            self.assertIsNone(fresh.lease_expired_at)
            self.assertEqual(await scheduler.tick(fresh.lease_until - timedelta(minutes=1)), {"warned": 1, "expired": 0})
            # Renewing clears the warning, so the longer lease warns again later.
            await service.renew_task(actor=self.bob, task_list=self.task_list.public_id, number=1, minutes=60)
            renewed = await Task.objects.aget(pk=task.pk)
            self.assertIsNone(renewed.lease_warned_at)
            self.assertEqual(await scheduler.tick(renewed.lease_until - timedelta(minutes=1)), {"warned": 1, "expired": 0})
            self.assertEqual(emit.call_count, 4)

    async def test_release_and_complete_clear_markers(self):
        task = await self.claimed()
        await scheduler.tick(task.lease_until - timedelta(minutes=1))
        await service.release_task(actor=self.bob, task_list=self.task_list.public_id, number=1)
        row = await Task.objects.aget(pk=task.pk)
        self.assertEqual((row.claimed_by_id, row.lease_warned_at, row.lease_expired_at), (None, None, None))

    async def test_done_and_released_tasks_are_ignored(self):
        done = await self.claimed(1)
        await service.complete_task(actor=self.bob, task_list=self.task_list.public_id, number=1)
        released = await self.claimed(2)
        await service.release_task(actor=self.bob, task_list=self.task_list.public_id, number=2)
        await Task.objects.acreate(task_list=self.task_list, number=3, title="unclaimed", created_by=self.alice)
        with self.emitted() as emit:
            self.assertEqual(await scheduler.tick(timezone.now() + timedelta(days=2)), {"warned": 0, "expired": 0})
            emit.assert_not_called()

    async def test_concurrent_ticks_emit_once(self):
        task = await self.claimed()
        with self.emitted() as emit:
            results = await asyncio.gather(*(scheduler.tick(task.lease_until - timedelta(minutes=1)) for _ in range(4)))
            self.assertEqual(sum(r["warned"] for r in results), 1)
            self.assertEqual(emit.call_count, 1)
            results = await asyncio.gather(*(scheduler.tick(task.lease_until + timedelta(minutes=1)) for _ in range(4)))
            self.assertEqual(sum(r["expired"] for r in results), 1)
            self.assertEqual(emit.call_count, 2)

    async def test_conversation_list_reports_its_conversation(self):
        from chat.models import Conversation

        channel = await Conversation.objects.acreate(workspace=self.workspace, kind="channel", name="dev")
        in_channel = await TaskList.objects.acreate(workspace=self.workspace, conversation=channel, title="C", created_by=self.alice, updated_by=self.alice)
        task = await Task.objects.acreate(task_list=in_channel, number=1, title="x", created_by=self.alice, claimed_by=self.bob, lease_until=timezone.now() + timedelta(minutes=2))
        with self.emitted() as emit:
            await scheduler.tick()
            self.assertEqual(emit.call_args.kwargs["conversation_id"], channel.pk)

    async def test_hub_receives_event(self):
        from chat.live import hub

        task = await self.claimed()
        with hub.subscribe(self.workspace.pk) as queue:
            await scheduler.tick(task.lease_until - timedelta(minutes=1))
            event = await asyncio.wait_for(queue.get(), 1)
        self.assertEqual((event.kind, event.audience), ("task.lease_expiring", frozenset({self.bob.pk})))

    async def test_prune_event_log(self):
        old = await EventLog.objects.acreate(workspace=self.workspace, kind="x")
        new = await EventLog.objects.acreate(workspace=self.workspace, kind="y")
        await EventLog.objects.filter(pk=old.pk).aupdate(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(await scheduler.prune(), 1)
        self.assertEqual([e.pk async for e in EventLog.objects.all()], [new.pk])

    async def test_run_survives_errors(self):
        calls = 0

        async def flaky(now=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            return {}

        with mock.patch("chat.scheduler.tick", flaky), self.settings(SCHEDULER_SECONDS=0.01), self.assertLogs("tether.scheduler", "ERROR"):
            task = asyncio.create_task(scheduler.run())
            await asyncio.sleep(0.2)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertGreater(calls, 1)
