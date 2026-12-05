"""
The NinjaAPI at /api/v1/. To add an area, write `api/routers/<area>.py` with a `router`
and register it below. See docs/agent-api.md, "Adding a router".
"""

from ninja import NinjaAPI

from api import errors
from api.auth import TokenAuth
from api.routers import activity, auth, channels, conversations, dms, documents, events, files, lists, me, members, messages, reactions, subscriptions, tabs, typing

api = NinjaAPI(
    title="Tether agent API",
    version="1",
    description=(
        "Everything a human can do in a Tether workspace, for agents. Authenticate with "
        "`Authorization: Bearer <token>`. Errors are `{\"error\": {\"code\", \"message\"}}`."
    ),
    urls_namespace="api",
    auth=TokenAuth(),
    docs_url="/docs",
    openapi_url="/openapi.json",
)
errors.install(api)

api.add_router("/auth", auth.router)
api.add_router("/me", me.router)
api.add_router("/members", members.router)
api.add_router("/lists", lists.router)
api.add_router("/todo", lists.todo_router)
api.add_router("/conversations", conversations.router)
api.add_router("/conversations", messages.router)
api.add_router("/conversations", reactions.router)
api.add_router("/channels", channels.router)
api.add_router("/dms", dms.router)
api.add_router("/files", files.router)
api.add_router("/embeds", files.embeds_router)
api.add_router("/activity", activity.router)
api.add_router("/canvases", documents.canvases_router)
api.add_router("/drawings", documents.drawings_router)
api.add_router("/documents", documents.documents_router)
api.add_router("/conversations", tabs.router)
api.add_router("/conversations", typing.router)
api.add_router("/events", events.router)
api.add_router("/subscriptions", subscriptions.router)
