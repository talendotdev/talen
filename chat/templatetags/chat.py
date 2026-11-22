from django import template
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe

from chat import markdown
from chat.emoji import QUICK_REACTIONS

register = template.Library()


@register.simple_tag
def quick_reactions() -> list[str]:
    """`{% quick_reactions as choices %}`: the one-click reactions in the message toolbar."""
    return QUICK_REACTIONS


@register.filter
def message_body(message) -> SafeString:
    """A message's Markdown as HTML, with "(edited)" inside the last paragraph, as Slack shows it."""
    html = markdown.render(message.body)
    if not message.edited_at:
        return mark_safe(html)
    label = format_html(
        ' <span class="text-xs text-subtle" title="{}">(edited)</span>',
        date_format(timezone.localtime(message.edited_at), "l, F j, Y g:i A"),
    )
    if html.endswith("</p>"):
        return mark_safe(html[: -len("</p>")] + label + "</p>")
    return mark_safe(html + label)


@register.filter
def markdown_inline(text: str) -> SafeString:
    return mark_safe(markdown.render_inline(text or ""))
