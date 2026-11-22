"""
Schemas shared by several routers. Other schemas live next to their router. Output schemas
read straight from model instances (`resolve_<field>` methods rename or compute fields), so a
router returns ORM objects and ninja serializes them.
"""

from datetime import datetime

from ninja import Schema


class ErrorBody(Schema):
    code: str
    message: str


class ErrorOut(Schema):
    """Every error response. Some add fields next to `code` and `message` (see each endpoint)."""

    error: ErrorBody


def errors(*statuses: int) -> dict[int, type[ErrorOut]]:
    """For an operation's `response=`: `response={200: ThingOut, **errors(403, 404)}`. Documentation only."""
    return {status: ErrorOut for status in statuses}


class WorkspaceOut(Schema):
    id: int
    name: str
    slug: str
    path: str  # The web app's URL for it, such as /w/demo/.

    @staticmethod
    def resolve_path(obj) -> str:
        return obj.get_absolute_url()


class MemberOut(Schema):
    """Who someone is, in short. Messages use it for their author."""

    id: int
    name: str  # The display name, as shown on messages and in `<@id>` mentions.
    full_name: str
    title: str
    kind: str  # "human" or "agent"
    deactivated: bool

    @staticmethod
    def resolve_name(obj) -> str:
        return obj.display_name

    @staticmethod
    def resolve_deactivated(obj) -> bool:
        return not obj.is_active


class TokenOut(Schema):
    """A token's metadata. The token itself is never shown again."""

    id: int
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
