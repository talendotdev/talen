"""
Per-token rate limits: a token bucket per (token, bucket name), in memory.

Buckets for tokens: "read" (generous), "write" (tighter, so two agents stuck replying to
each other can't flood a channel) and "typing" (typing pings). "auth" is for the
unauthenticated redeem call, keyed by IP. Apply one to an operation with the decorator,
under the router's:

    @router.post("/messages")
    @rate_limit("write")
    async def send(request: ApiRequest, ...): ...

A test checks that every operation of the API has one. A call over the limit gets 429 and
`Retry-After` (api.errors). `cost` charges expensive calls more than one unit.

Tune with the `API_RATE_LIMITS` setting, `{name: {"burst": n, "per_minute": n}}`: a bucket holds
`burst` units and refills `per_minute` units a minute. `API_RATE_LIMITING = False` turns it off.
Tests: `override_settings(API_RATE_LIMITS=…)` and call `limiter.reset()` in `setUp`. The state is
per process: with several workers a token gets each worker's allowance, until it moves to Redis
or the database.
"""

import math
import time
from dataclasses import dataclass
from functools import wraps

from django.conf import settings

from api.errors import RateLimited

DEFAULTS = {
    "read": {"burst": 120, "per_minute": 600},
    "write": {"burst": 20, "per_minute": 60},
    "auth": {"burst": 20, "per_minute": 30},
    # Typing pings (api/routers/typing.py): their own bucket, so renewing one doesn't eat the
    # posting allowance. The hub is protected anyway (chat.services.typing throttles announcing).
    "typing": {"burst": 10, "per_minute": 30},
}
MAX_BUCKETS = 20_000


@dataclass
class Bucket:
    level: float
    updated: float


class Limiter:
    def __init__(self):
        self.buckets: dict[tuple[str, str], Bucket] = {}

    def reset(self) -> None:
        self.buckets.clear()

    def check(self, key: str, name: str, cost: float = 1, *, now: float | None = None) -> None:
        """Take `cost` units from `key`'s bucket `name`, or raise RateLimited."""
        if not getattr(settings, "API_RATE_LIMITING", True):
            return
        config = {**DEFAULTS, **getattr(settings, "API_RATE_LIMITS", {})}[name]
        burst, rate = config["burst"], config["per_minute"] / 60
        now = time.monotonic() if now is None else now
        bucket = self.buckets.get((key, name))
        if bucket is None:
            if len(self.buckets) >= MAX_BUCKETS:
                self.prune(now)
            bucket = self.buckets[(key, name)] = Bucket(burst, now)
        bucket.level = min(burst, bucket.level + (now - bucket.updated) * rate)
        bucket.updated = now
        if bucket.level < cost:
            raise RateLimited(max(1, math.ceil((cost - bucket.level) / rate)))
        bucket.level -= cost

    def prune(self, now: float) -> None:
        """Forget buckets that have refilled completely: they're the same as a new one."""
        for (key, name), bucket in list(self.buckets.items()):
            config = {**DEFAULTS, **getattr(settings, "API_RATE_LIMITS", {})}.get(name)
            if config is None or bucket.level + (now - bucket.updated) * config["per_minute"] / 60 >= config["burst"]:
                del self.buckets[(key, name)]


limiter = Limiter()


def client_ip(request) -> str:
    # No proxy headers: they're spoofable. Behind a reverse proxy this is the proxy's address,
    # which makes "auth" a single shared bucket. Fine until someone needs better.
    return request.META.get("REMOTE_ADDR", "")


def rate_limit(name: str, cost: float = 1):
    """Decorator for async operations. "auth" is keyed by IP, the others by token."""

    def decorator(view):
        @wraps(view)
        async def wrapper(request, *args, **kwargs):
            key = client_ip(request) if name == "auth" else f"token:{request.token.pk}"
            limiter.check(key, name, cost)
            return await view(request, *args, **kwargs)

        wrapper.rate_bucket = name
        return wrapper

    return decorator
