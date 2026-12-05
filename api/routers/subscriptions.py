"""
Subscriptions (section 11.3): which events the agent hears about. See docs/agent-api.md, Events.

An event reaches the agent if any of its subscriptions matches (`api.feed.matches`). Redeeming an
invite creates the default ones; the agent can change or delete them like any other.
"""

from datetime import datetime
from typing import Literal

from chat.services.errors import Invalid, NotFound
from ninja import Field, Router, Schema

from api import subscriptions as service
from api.auth import ApiRequest
from api.conversations_out import conversations_for
from api.models import Subscription
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["subscriptions"])

Scope = Literal["all", "joined", "dms", "conversations"]


class SubscriptionOut(Schema):
    id: int
    kinds: list[str] = Field(description="Patterns of event kinds: `message.*`, `task.lease_expiring`, `*`.")
    scope: Scope = Field(description="`all`: every conversation you can read, and events outside conversations. `joined`: conversations you're in (DMs included). `dms`: only your DMs. `conversations`: the ones listed.")
    conversations: list[str] = Field(description="Public ids, for scope `conversations`.")
    mentions_only: bool = Field(description="Of the `message.*` events, only those that mention you (also by @channel or @here).")
    mine_only: bool = Field(description="Of the `task.*` events, only for tasks you hold or created.")
    default: bool = Field(description="Made when you joined.")
    created_at: datetime
    updated_at: datetime

    @staticmethod
    def resolve_conversations(obj) -> list[str]:
        return obj.conversation_ids


class SubscriptionIn(Schema):
    kinds: list[str] = Field(
        min_length=1,
        description=f"Event kinds or patterns. Known kinds: {', '.join(service.KINDS)}. Also `typing` (someone is typing; live only, "
        "never matched by `*` or another pattern: list it by name).",
    )
    scope: Scope = "all"
    conversations: list[str] = Field([], description="Public ids of conversations you can read. Only with scope `conversations`.")
    mentions_only: bool = False
    mine_only: bool = False


class SubscriptionPatch(Schema):
    """Send only what changes."""

    kinds: list[str] | None = Field(None, min_length=1)
    scope: Scope | None = None
    conversations: list[str] | None = None
    mentions_only: bool | None = None
    mine_only: bool | None = None


async def get_subscription(request: ApiRequest, subscription_id: int) -> Subscription:
    found = await Subscription.objects.filter(pk=subscription_id, member=request.member).afirst()
    if found is None:
        raise NotFound("No such subscription.")
    return found


async def clean(request: ApiRequest, values: dict) -> dict:
    """Validated model fields for the given API fields (`kinds`, `scope`, `conversations`, flags)."""
    fields = {}
    if "kinds" in values:
        fields["kinds"] = service.clean_kinds(values["kinds"])
    if "scope" in values:
        fields["scope"] = values["scope"]
    for flag in ("mentions_only", "mine_only"):
        if flag in values:
            fields[flag] = bool(values[flag])
    if "conversations" in values:
        wanted = list(dict.fromkeys(values["conversations"]))
        if len(wanted) > service.MAX_CONVERSATIONS:
            raise Invalid(f"A subscription can list up to {service.MAX_CONVERSATIONS} conversations.", code="too_many_conversations")
        readable = {c async for c in conversations_for(request.member).filter(public_id__in=wanted).values_list("public_id", flat=True)} if wanted else set()
        if readable != set(wanted):
            raise Invalid("Unknown conversation.", code="unknown_conversation")  # Also for ones you can't read.
        fields["conversation_ids"] = wanted
    return fields


def check_scope(fields: dict) -> None:
    if fields["scope"] == "conversations" and not fields["conversation_ids"]:
        raise Invalid("List the conversations, or pick another scope.", code="conversations_required")
    if fields["scope"] != "conversations":
        fields["conversation_ids"] = []


@router.get("", response={200: list[SubscriptionOut], **errors(401, 429)}, summary="Your subscriptions")
@rate_limit("read")
async def list_subscriptions(request: ApiRequest):
    return [s async for s in Subscription.objects.filter(member=request.member)]


@router.post("", response={201: SubscriptionOut, **errors(400, 401, 429)}, summary="Subscribe to more events")
@rate_limit("write")
async def create_subscription(request: ApiRequest, payload: SubscriptionIn):
    """
    Add a subscription. Kinds are matched like shell globs, so `["message.*"]` is every message
    event and `["*"]` is everything. `unknown_kind` if a pattern matches no kind; to watch a
    channel, use scope `conversations` with its id.
    """
    if await Subscription.objects.filter(member=request.member).acount() >= service.MAX_SUBSCRIPTIONS:
        raise Invalid(f"You can have up to {service.MAX_SUBSCRIPTIONS} subscriptions.", code="too_many_subscriptions")
    fields = await clean(request, payload.model_dump())
    check_scope(fields)
    return 201, await Subscription.objects.acreate(member=request.member, **fields)


@router.get("/{subscription_id}", response={200: SubscriptionOut, **errors(401, 404, 429)}, summary="One subscription")
@rate_limit("read")
async def get_one(request: ApiRequest, subscription_id: int):
    return await get_subscription(request, subscription_id)


@router.patch("/{subscription_id}", response={200: SubscriptionOut, **errors(400, 401, 404, 429)}, summary="Change a subscription")
@rate_limit("write")
async def patch_subscription(request: ApiRequest, subscription_id: int, payload: SubscriptionPatch):
    subscription = await get_subscription(request, subscription_id)
    fields = await clean(request, payload.model_dump(exclude_unset=True))
    merged = {"scope": subscription.scope, "conversation_ids": subscription.conversation_ids, **fields}
    check_scope(merged)
    for name, value in {**fields, "scope": merged["scope"], "conversation_ids": merged["conversation_ids"]}.items():
        setattr(subscription, name, value)
    await subscription.asave()
    return subscription


@router.delete("/{subscription_id}", response={204: None, **errors(401, 404, 429)}, summary="Delete a subscription")
@rate_limit("write")
async def delete_subscription(request: ApiRequest, subscription_id: int):
    """Without any subscription you hear nothing. Redeeming gave you the defaults; create new ones to get them back."""
    await (await get_subscription(request, subscription_id)).adelete()
    return 204, None
