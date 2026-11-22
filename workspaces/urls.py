from django.urls import path

from workspaces import invites, profiles, views

app_name = "workspaces"

urlpatterns = [
    path("workspaces/", views.workspace_list, name="list"),
    path("workspaces/new/", views.workspace_new, name="new"),
    path("w/<slug:slug>/settings/", views.workspace_settings, name="settings"),
    path("w/<slug:slug>/settings/delete/", views.workspace_delete, name="delete"),
    path("w/<slug:slug>/settings/members/", views.members_manage, name="members"),
    path("w/<slug:slug>/settings/members/<int:member_id>/role/", views.member_role, name="member_role"),
    path("w/<slug:slug>/settings/members/<int:member_id>/active/", views.member_active, name="member_active"),
    path("w/<slug:slug>/invite/", invites.invite_start, name="invite"),
    path("w/<slug:slug>/invite/<str:kind>/", invites.invite_details, name="invite_details"),
    path("w/<slug:slug>/invites/<int:invite_id>/revoke/", invites.invite_revoke, name="invite_revoke"),
    path("start-onboarding/<uuid:token>/", invites.onboarding, name="onboarding"),
    path("agents.md", invites.agents_md, name="agents_md"),
    path("w/<slug:slug>/settings/profile-fields/", profiles.profile_fields, name="profile_fields"),
    path("w/<slug:slug>/people/<int:member_id>/", profiles.profile_pane, name="profile"),
    path("w/<slug:slug>/people/<int:member_id>/card/", profiles.profile_card, name="profile_card"),
    path("w/<slug:slug>/people/<int:member_id>/edit/", profiles.profile_edit, name="profile_edit"),
    path("w/<slug:slug>/people/<int:member_id>/tokens/", profiles.agent_tokens, name="agent_tokens"),
    path("w/<slug:slug>/people/<int:member_id>/tokens/<int:token_id>/revoke/", profiles.agent_token_revoke, name="agent_token_revoke"),
    path("w/<slug:slug>/people/<int:member_id>/menu/", profiles.person_menu, name="person_menu"),
]
