"""
Bearer-token authentication for the API (`Authorization: Bearer tether_…`).

A good token sets, on the request:
- `request.token`: the AgentToken,
- `request.member`: its Member, active, with `workspace` loaded,
- `request.workspace`: the member's workspace (the token's, since URLs have no slug),
- `request.origin`: `token:<id>`, to pass as `origin=` to services and `chat.events.emit`.

A missing, unknown or revoked token, or a deactivated member, is a 401 (api.errors). Type
operations' first argument as `ApiRequest`. Authentication is async: ninja awaits `authenticate`
when the operation is `async def`.

No CSRF: ninja exempts views whose auth isn't cookie based, and nothing here reads cookies.
"""

from django.http import HttpRequest
from ninja.security import HttpBearer

from api import tokens
from api.models import AgentToken
from workspaces.models import Member, Workspace


class ApiRequest(HttpRequest):
    token: AgentToken
    member: Member
    workspace: Workspace
    origin: str


class TokenAuth(HttpBearer):
    async def authenticate(self, request: HttpRequest, token: str) -> AgentToken | None:
        record = await tokens.verify(token)
        if record is None:
            return None  # Ninja answers 401, which api.errors renders.
        request.token = record
        request.member = record.member
        request.workspace = record.member.workspace
        request.origin = record.origin
        return record
