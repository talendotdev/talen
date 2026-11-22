"""Loading the data behind the profile responses (`/me`, `/members/{id}`)."""

from datetime import datetime

from ninja import Schema

from api.schemas import MemberOut
from workspaces.models import Member
from workspaces.profiles import profile_entries


class ProfileFieldOut(Schema):
    id: int
    label: str
    kind: str  # "text" (Markdown), "date" (YYYY-MM-DD) or "link"
    value: str


class ProfileOut(MemberOut):
    """A member's profile. Build it with `load_profile`, which fetches what the resolvers read."""

    timezone: str
    local_time: datetime | None
    managers: list[MemberOut]
    reports: list[MemberOut]
    fields: list[ProfileFieldOut]

    # `managers` and `reports` are also the names of the model's related managers (not loaded
    # lists), and local_time is computed, so they come from attributes `load_profile` sets.
    @staticmethod
    def resolve_managers(obj) -> list[Member]:
        return obj.loaded_managers

    @staticmethod
    def resolve_reports(obj) -> list[Member]:
        return obj.loaded_reports

    @staticmethod
    def resolve_fields(obj) -> list[dict]:
        return obj.loaded_fields


async def load_profile(member: Member) -> Member:
    """Load what `ProfileOut` reads onto `member` (a few queries) and return it."""
    member.loaded_managers = [m async for m in member.managers.order_by("display_name")]
    member.loaded_reports = [m async for m in member.reports.order_by("display_name")]
    member.loaded_fields = [
        {"id": e["field"].pk, "label": e["field"].label, "kind": e["field"].kind, "value": e["value"]} for e in await profile_entries(member)
    ]
    return member
