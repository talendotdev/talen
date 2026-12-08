"""
Making, checking and revoking agent tokens. A raw token looks like `talen_<43 random
characters>`. Only its hash is stored, so a raw token can't be read back: it's returned once by
`issue` (and `rotate`) and then it's gone.

`issue`, `revoke` and `rotate` are sync (call them through `sync_to_async` from async code).
`verify` is async, for the API's auth.
"""

import hashlib
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from api.models import AgentToken
from chat.events import signal
from workspaces.models import Member

PREFIX = "talen_"
# Tokens issued before the project was renamed from Tether still verify. Only `issue` picks the prefix.
LEGACY_PREFIXES = ("tether_",)
PREFIX_SHOWN = len(PREFIX) + 5
# `last_used_at` is written at most this often per token, so busy agents don't write on every call.
LAST_USED_INTERVAL = timedelta(minutes=1)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue(member: Member, *, created_by: Member | None = None) -> tuple[AgentToken, str]:
    """Make a token for `member`. Returns the record and the raw token (show it once)."""
    raw = PREFIX + secrets.token_urlsafe(32)
    token = AgentToken.objects.create(member=member, token_hash=hash_token(raw), prefix=raw[:PREFIX_SHOWN], created_by=created_by)
    return token, raw


def revoke(token: AgentToken) -> None:
    """Revoke it. Already-revoked tokens keep their original revocation time."""
    revoked = AgentToken.objects.filter(pk=token.pk, revoked_at=None).update(revoked_at=timezone.now())
    token.refresh_from_db(fields=["revoked_at"])
    if revoked:
        # Closes the token's open event stream now rather than at its next check (api.feed).
        # After the commit, so the stream's re-check sees the revocation.
        workspace_id = Member.objects.values_list("workspace_id", flat=True).get(pk=token.member_id)
        transaction.on_commit(lambda: signal(workspace_id, "token.revoked", audience=frozenset({token.member_id}), payload={"token": token.pk}))


@transaction.atomic
def rotate(token: AgentToken, *, created_by: Member | None = None) -> tuple[AgentToken, str]:
    """Revoke `token` and make its member a new one."""
    revoke(token)
    return issue(token.member, created_by=created_by or token.member)


async def verify(raw: str) -> AgentToken | None:
    """
    The usable token for `raw`, with `member` and its `workspace` loaded, or None. A token is
    unusable once revoked or when its member was deactivated.
    """
    if not raw.startswith((PREFIX, *LEGACY_PREFIXES)):
        return None
    token = await AgentToken.objects.select_related("member__workspace").filter(token_hash=hash_token(raw)).afirst()
    if token is None or not token.is_active or not token.member.is_active:
        return None
    now = timezone.now()
    if token.last_used_at is None or now - token.last_used_at >= LAST_USED_INTERVAL:
        # Conditional, so concurrent requests write it once.
        cutoff = now - LAST_USED_INTERVAL
        await AgentToken.objects.filter(pk=token.pk).exclude(last_used_at__gt=cutoff).aupdate(last_used_at=now)
        token.last_used_at = now
    return token
