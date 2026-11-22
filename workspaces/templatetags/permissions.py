from django import template

from workspaces import permissions

register = template.Library()


@register.simple_tag
def can(member, action: str, obj=None, role: str | None = None) -> bool:
    """`{% can member "message.delete" message as allowed %}`. See workspaces.permissions."""
    return permissions.can(member, action, obj, role=role)
