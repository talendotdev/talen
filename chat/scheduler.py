"""
The scheduler: the one place Tether does things on a timer. `run()` is an asyncio loop started
from the ASGI lifespan (tether/asgi.py); each pass is `tick()`.

What a pass does:

- Lease warnings. A claimed task whose lease ends within `LEASE_WARNING_MINUTES` and hasn't been
  warned about gets `lease_warned_at` set and a `task.lease_expiring` event for its holder.
- Lease expiries. A task whose lease has run out, still held and not done, gets
  `lease_expired_at` set and a `task.lease_expired` event for the holder.

Both events are personal (`audience` is the holder). Each is guarded by a conditional update
(`filter(pk=…, lease_warned_at=None).aupdate(…)`), and an event goes out only when that update
changed a row, so several processes (or an overlapping pass) emit once. Claiming and renewing
clear both fields (chat.services.tasks), so each lease warns and expires at most once. Every
lease option is at least 30 minutes, so the warning never lands before the lease is half over.

The hourly `prune()` is where the event log is trimmed (EventLog rows older than 7 days).
"""

import asyncio
import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone

from chat import events
from chat.models import EventLog, Task
from tether.db import release_db

logger = logging.getLogger("tether.scheduler")

EVENT_LOG_DAYS = 7
PRUNE_EVERY = timedelta(hours=1)


def lease_payload(task: Task) -> dict:
    task_list = task.task_list
    return {
        "list": task_list.public_id,
        "number": task.number,
        "lease_until": task.lease_until.isoformat(),
        "renew_url": f"/api/v1/lists/{task_list.public_id}/tasks/{task.number}/renew",
    }


async def announce(task: Task, kind: str) -> None:
    task_list = task.task_list
    await events.emit(
        task_list.workspace_id,
        kind,
        conversation_id=task_list.conversation_id or 0,
        audience=frozenset({task.claimed_by_id}),
        actor_id=None,
        payload=lease_payload(task),
    )


def held(now: datetime):
    """Tasks someone holds a lease on and hasn't finished."""
    return Task.objects.filter(claimed_by__isnull=False, lease_until__isnull=False, done_at=None).select_related("task_list")


async def tick(now: datetime | None = None) -> dict[str, int]:
    """One pass. Returns how many warnings and expiries it announced."""
    now = now or timezone.now()
    warning = timedelta(minutes=settings.LEASE_WARNING_MINUTES)
    counts = {"warned": 0, "expired": 0}

    soon = held(now).filter(lease_warned_at=None, lease_until__gt=now, lease_until__lte=now + warning)
    async for task in soon:
        # Only whoever's update changes the row announces it.
        if await Task.objects.filter(pk=task.pk, lease_warned_at=None, lease_until=task.lease_until).aupdate(lease_warned_at=now):
            await announce(task, "task.lease_expiring")
            counts["warned"] += 1

    lapsed = held(now).filter(lease_expired_at=None, lease_until__lte=now)
    async for task in lapsed:
        if await Task.objects.filter(pk=task.pk, lease_expired_at=None, lease_until=task.lease_until).aupdate(lease_expired_at=now):
            await announce(task, "task.lease_expired")
            counts["expired"] += 1
    return counts


async def prune(now: datetime | None = None) -> int:
    """Delete event log rows older than 7 days. Returns how many went. """
    now = now or timezone.now()
    deleted, _ = await EventLog.objects.filter(created_at__lt=now - timedelta(days=EVENT_LOG_DAYS)).adelete()
    return deleted


async def run() -> None:
    """Tick every `SCHEDULER_SECONDS` until cancelled. A failing pass is logged and the loop carries on."""
    logger.info("Scheduler started (every %ss).", settings.SCHEDULER_SECONDS)
    last_prune: datetime | None = None
    try:
        while True:
            try:
                await tick()
                now = timezone.now()
                if last_prune is None or now - last_prune >= PRUNE_EVERY:
                    await prune(now)
                    last_prune = now
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler pass failed.")
            await release_db()
            await asyncio.sleep(settings.SCHEDULER_SECONDS)
    finally:
        logger.info("Scheduler stopped.")
