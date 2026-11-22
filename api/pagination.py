"""
Cursor pagination for list endpoints: `?cursor=<opaque>&limit=<n>`, and the response is
`{"items": […], "next_cursor": "…" | null}`. Pass `next_cursor` back as `cursor` for the next page;
null means that was the last one. Cursors are keyset based, so they stay valid while rows are
added or removed.

In a router:

    class Filters(CursorParams):          # add the endpoint's own filters
        q: str = ""

    @router.get("/things", response=Page[ThingOut])
    async def things(request: ApiRequest, filters: Query[Filters]):
        return await paginate(Thing.objects.filter(workspace_id=request.workspace.pk), filters)

`paginate` orders by `order_by` (a unique field, `pk` by default; a leading `-` for newest first).
Message history needs its own cursor (a message `ts`, with `before` and `after`) and doesn't use this.
"""

import base64
import json
from typing import Generic, TypeVar

from chat.services.errors import Invalid
from django.db.models import QuerySet
from ninja import Field, Schema

T = TypeVar("T")
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


class CursorParams(Schema):
    cursor: str | None = Field(None, description="The `next_cursor` of the previous page.")
    limit: int = Field(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)


class Page(Schema, Generic[T]):
    items: list[T]
    next_cursor: str | None = Field(None, description="Pass it as `cursor` for the next page. Null on the last page.")


def encode_cursor(value) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def decode_cursor(cursor: str):
    try:
        return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError:
        raise Invalid("That cursor isn't valid.", code="invalid_cursor") from None


async def paginate(qs: QuerySet, params: CursorParams, *, order_by: str = "pk") -> dict:
    """One page of `qs`, as `{"items": [model instances], "next_cursor": …}` for a `Page[Schema]` response."""
    descending = order_by.startswith("-")
    field = order_by.lstrip("-")
    if params.cursor:
        value = decode_cursor(params.cursor)
        try:
            qs = qs.filter(**{f"{field}__{'lt' if descending else 'gt'}": value})
        except (TypeError, ValueError):
            raise Invalid("That cursor isn't valid.", code="invalid_cursor") from None
    rows = [row async for row in qs.order_by(order_by)[: params.limit + 1]]
    more = len(rows) > params.limit
    rows = rows[: params.limit]
    return {"items": rows, "next_cursor": encode_cursor(getattr(rows[-1], "pk" if field == "pk" else field)) if more else None}
