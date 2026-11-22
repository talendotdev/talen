from django import template

from chat.models import REACTION_EMOJI

register = template.Library()


@register.simple_tag
def reaction_emoji() -> list[str]:
    """`{% reaction_emoji as choices %}`: the emoji offered in the reaction picker."""
    return REACTION_EMOJI
