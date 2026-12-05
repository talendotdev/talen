from django.urls import path, register_converter

from chat import documents, embeds, tabs, tasks, uploads, views
from chat.ids import ConversationIdConverter, FileIdConverter, MessageTsConverter

register_converter(ConversationIdConverter, "cid")
register_converter(FileIdConverter, "fid")
register_converter(MessageTsConverter, "ts")

app_name = "chat"

conversation = "w/<slug:slug>/<cid:conversation_id>/"
# Slack's permalink shape: the message's ts without the dot (chat.ids).
message = conversation + "p<ts:message_ts>/"

urlpatterns = [
    path("w/<slug:slug>/", views.workspace_home, name="workspace_home"),
    path("w/<slug:slug>/events/", views.events_view, name="events"),
    path("w/<slug:slug>/events/refresh/", views.live_refresh, name="live_refresh"),
    path("w/<slug:slug>/channels/", views.channel_browse, name="channel_browse"),
    path("w/<slug:slug>/channels/new/", views.channel_new, name="channel_new"),
    path("w/<slug:slug>/members/", views.member_picker, name="member_picker"),
    path("w/<slug:slug>/dm/", views.dm_start, name="dm_start"),
    path("w/<slug:slug>/dms/", views.dms_home, name="dms"),
    path("w/<slug:slug>/activity/", views.activity_home, name="activity"),
    path("w/<slug:slug>/files/", documents.files_home, name="files"),
    path("w/<slug:slug>/uploads/", uploads.upload_new, name="upload_new"),
    path("w/<slug:slug>/uploads/<int:upload_id>/delete/", uploads.upload_delete, name="upload_delete"),
    path("w/<slug:slug>/uploads/<int:upload_id>/<str:name>", uploads.upload_file, name="upload"),
    path("w/<slug:slug>/embeds/<int:embed_id>/image", embeds.embed_image, name="embed_image"),
    path("w/<slug:slug>/embeds/<int:embed_id>/remove/", embeds.embed_remove, name="embed_remove"),
    # Links from before canvases and drawings had public ids.
    path("w/<slug:slug>/canvases/<int:pk>/", documents.legacy_redirect, {"kind": "canvas"}),
    path("w/<slug:slug>/drawings/<int:pk>/", documents.legacy_redirect, {"kind": "drawing"}),
    path("w/<slug:slug>/files/<str:kind>/<str:item_id>/menu/", documents.file_menu, name="file_menu"),
    path("w/<slug:slug>/new/<str:kind>/", documents.document_new, name="document_new"),
    path("w/<slug:slug>/canvases/<fid:doc_id>/", documents.canvas_view, name="canvas"),
    path("w/<slug:slug>/canvases/<fid:doc_id>/content/", documents.canvas_content, name="canvas_content"),
    path("w/<slug:slug>/todo/", tasks.todo_home, name="todo"),
    path("w/<slug:slug>/todo/panel/", tasks.todo_panel, name="todo_panel"),
    path("w/<slug:slug>/lists/<fid:doc_id>/", tasks.list_view, name="list"),
    path("w/<slug:slug>/lists/<fid:doc_id>/tasks/new/", tasks.task_new, name="task_new"),
    path("w/<slug:slug>/lists/<fid:doc_id>/tasks/<int:number>/", tasks.task_view, name="task"),
    path("w/<slug:slug>/lists/<fid:doc_id>/tasks/<int:number>/action/", tasks.task_action, name="task_action"),
    path("w/<slug:slug>/lists/<fid:doc_id>/tasks/<int:number>/replies/", tasks.task_comment, name="task_comment"),
    path("w/<slug:slug>/drawings/<fid:doc_id>/", documents.drawing_view, name="drawing"),
    path("w/<slug:slug>/drawings/<fid:doc_id>/scene/", documents.drawing_scene, name="drawing_scene"),
    path("w/<slug:slug>/drawings/<fid:doc_id>/preview.svg", documents.drawing_preview, name="drawing_preview"),
    path("w/<slug:slug>/docs/<str:kind>/<fid:doc_id>/rename/", documents.document_rename, name="document_rename"),
    path("w/<slug:slug>/docs/<str:kind>/<fid:doc_id>/delete/", documents.document_delete, name="document_delete"),
    path("w/<slug:slug>/docs/<str:kind>/<fid:doc_id>/share/", documents.document_share, name="document_share"),
    path("w/<slug:slug>/activity/read/", views.activity_read_all, name="activity_read_all"),
    path("w/<slug:slug>/activity/<int:activity_id>/", views.activity_open, name="activity_open"),
    path("w/<slug:slug>/switcher/", views.switcher, name="switcher"),
    path("w/<slug:slug>/members.json", views.mention_candidates, name="mention_candidates"),
    path("w/<slug:slug>/channels.json", views.channel_candidates, name="channel_candidates"),
    path("w/<slug:slug>/sections/new/", views.section_form, name="section_new"),
    path("w/<slug:slug>/sections/<int:section_id>/", views.section_form, name="section_edit"),
    path("w/<slug:slug>/sections/<int:section_id>/action/", views.section_action, name="section_action"),
    path(conversation, views.conversation_view, name="conversation"),
    path(conversation + "messages/", views.messages_view, name="messages"),
    path(conversation + "join/", views.join_view, name="join"),
    path(conversation + "leave/", views.leave_view, name="leave"),
    path(conversation + "notify/", views.notify_view, name="notify"),
    path(conversation + "typing/", views.typing_view, name="typing"),
    path(conversation + "section/", views.move_to_section, name="move_to_section"),
    path(conversation + "menu/", views.conversation_menu, name="context_menu"),
    path(conversation + "files/", tabs.conversation_files, name="conversation_files"),
    path(conversation + "tabs/", tabs.tab_bar, name="tab_bar"),
    path(conversation + "tabs/add/", tabs.add_menu, name="tab_add_menu"),
    path(conversation + "tabs/edit/", tabs.tabs_edit, name="tabs_edit"),
    path(conversation + "tabs/pin/", tabs.tab_pin, name="tab_pin"),
    path(conversation + "tabs/new/<str:kind>/", tabs.tab_form, name="tab_new"),
    path(conversation + "tabs/<int:tab_id>/", tabs.folder_menu, name="tab_folder"),
    path(conversation + "tabs/<int:tab_id>/menu/", tabs.tab_menu, name="tab_menu"),
    path(conversation + "tabs/<int:tab_id>/action/", tabs.tab_action, name="tab_action"),
    path(conversation + "tabs/<int:tab_id>/edit/<str:kind>/", tabs.tab_form, name="tab_edit"),
    path(conversation + "details/", views.channel_details, name="channel_details"),
    path(conversation + "details/<str:field>/", views.channel_field, name="channel_field"),
    path(conversation + "archive/", views.channel_archive, name="channel_archive"),
    path(conversation + "delete/", views.channel_delete, name="channel_delete"),
    path(conversation + "members/add/", views.channel_add, name="channel_add"),
    path(conversation + "members/remove/", views.channel_remove, name="channel_remove"),
    path(conversation + "privacy/", views.channel_privacy, name="channel_privacy"),
    path(message, views.message_view, name="message"),
    path(message + "edit/", views.message_edit, name="message_edit"),
    path(message + "delete/", views.message_delete, name="message_delete"),
    path(message + "thread/", views.thread_view, name="thread"),
    path(message + "replies/", views.reply_view, name="reply"),
    path(message + "reactions/", views.react_view, name="react"),
    path(message + "menu/", views.message_menu, name="message_menu"),
]
