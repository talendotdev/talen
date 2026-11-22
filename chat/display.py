"""Presentation decisions for message lists: day dividers and grouping of consecutive messages."""

from collections.abc import Sequence
from datetime import date, timedelta

from django.utils import timezone
from django.utils.formats import date_format

from chat.models import Message

# Consecutive messages from one author within this window share a single header.
GROUP_WINDOW = timedelta(minutes=5)


def day_label(day: date, today: date) -> str:
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return date_format(day, "l, F j" if day.year == today.year else "l, F j, Y")


def decorate(messages: Sequence[Message], previous: Message | None = None) -> Sequence[Message]:
    """
    Set `day_label` (a divider before the message, or None) and `continues`
    (same author as the previous message, so hide the avatar and name).

    `previous` is the message just before `messages[0]`, if any. Pass it so the
    first message of a page or a newly sent message is grouped correctly.
    Dates use the active timezone (see tether.middleware.timezone_middleware).
    """
    today = timezone.localdate()
    prev_day = timezone.localtime(previous.created_at).date() if previous else None
    for message in messages:
        day = timezone.localtime(message.created_at).date()
        message.day_label = day_label(day, today) if day != prev_day else None
        message.continues = (
            previous is not None
            and message.day_label is None
            and previous.author_id == message.author_id
            and message.created_at - previous.created_at < GROUP_WINDOW
        )
        previous, prev_day = message, day
    return messages
