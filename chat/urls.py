from django.urls import path, register_converter

from chat import views
from chat.ids import ConversationIdConverter

register_converter(ConversationIdConverter, "cid")

app_name = "chat"

urlpatterns = [
    path("w/<slug:slug>/", views.workspace_home, name="workspace_home"),
    path("w/<slug:slug>/channels/new/", views.channel_new, name="channel_new"),
    path("w/<slug:slug>/<cid:conversation_id>/", views.conversation_view, name="conversation"),
    path("w/<slug:slug>/<cid:conversation_id>/messages/", views.messages_view, name="messages"),
    path("w/<slug:slug>/<cid:conversation_id>/join/", views.join_view, name="join"),
]
