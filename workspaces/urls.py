from django.urls import path

from workspaces import views

app_name = "workspaces"

urlpatterns = [
    path("workspaces/", views.workspace_list, name="list"),
    path("workspaces/new/", views.workspace_new, name="new"),
    path("w/<slug:slug>/", views.home, name="home"),
]
