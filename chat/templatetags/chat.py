from django import template
from django.urls import reverse
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe

from chat import markdown
from chat.emoji import QUICK_REACTIONS

register = template.Library()


@register.simple_tag
def max_upload_bytes() -> int:
    """The upload size limit (settings.MAX_UPLOAD_BYTES), for uploads.js to check before sending."""
    from django.conf import settings

    return settings.MAX_UPLOAD_BYTES


@register.simple_tag
def quick_reactions() -> list[str]:
    """`{% quick_reactions as choices %}`: the one-click reactions in the message toolbar."""
    return QUICK_REACTIONS


@register.simple_tag
def message_html(message, viewer=None, conversation=None, edited=True) -> SafeString:
    """
    `{% message_html message viewer conversation %}`: the body's Markdown as HTML, with
    mentions named and linked to hover cards (needs chat.views.attach_mentions), mentions of
    the viewer highlighted, and "(edited)" inside the last paragraph, as Slack shows it.
    """
    card_url = ""
    if conversation is not None:
        card_url = reverse("workspaces:profile_card", kwargs={"slug": conversation.workspace.slug, "member_id": 0})
    html = markdown.render(
        message.body,
        members=getattr(message, "mention_map", None),
        viewer_id=getattr(viewer, "pk", None),
        card_url=card_url,
        channels=getattr(message, "channel_map", None),
        here=message.conversation_id,
    )
    if not message.edited_at or not edited:
        return mark_safe(html)
    label = format_html(
        ' <span class="text-xs text-subtle" title="{}" data-edited>(edited)</span>',
        date_format(timezone.localtime(message.edited_at), "l, F j, Y g:i A"),
    )
    if html.endswith("</p>"):
        return mark_safe(html[: -len("</p>")] + label + "</p>")
    return mark_safe(html + label)


@register.filter
def mentions(message, viewer) -> bool:
    """`{% if message|mentions:viewer %}`: the message mentions the viewer, or @channel or @here."""
    return getattr(viewer, "pk", None) in getattr(message, "mention_ids", ()) or bool(getattr(message, "mention_specials", ()))


@register.simple_tag
def channel_sign(channel) -> SafeString:
    """`{% channel_sign c %}{{ c.name }}`: "#", or a lock for a private channel, with no space after (chat.markdown.LOCK)."""
    return mark_safe(markdown.LOCK if channel.is_private else "#")


@register.filter
def hidden_for(card, viewer) -> bool:
    """`{% if card|hidden_for:viewer %}`: a link card (chat.links.Card) whose target this viewer may not see."""
    return card.hidden_for(viewer)


@register.filter
def markdown_inline(text: str) -> SafeString:
    return mark_safe(markdown.render_inline(text or ""))


@register.filter
def ago(value) -> str:
    """'just now' for the last minute, then Django's timesince ('5 minutes ago')."""
    from django.utils import timezone
    from django.utils.timesince import timesince

    if not value:
        return ""
    if (timezone.now() - value).total_seconds() < 60:
        return "just now"
    return f"{timesince(value).split(',')[0]} ago"


@register.filter
def remaining(value) -> str:
    """Time left until `value`, short: '45m', '3h 20m', '2d'. 'under a minute' when nearly up."""
    from django.utils import timezone

    if not value:
        return ""
    minutes = int((value - timezone.now()).total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 1440:
        hours, rest = divmod(minutes, 60)
        return f"{hours}h {rest}m" if rest else f"{hours}h"
    return f"{minutes // 1440}d"
