from django.contrib import admin

from workspaces.models import Member, Workspace


class MemberInline(admin.TabularInline):
    model = Member
    extra = 0
    raw_id_fields = ["user"]


@admin.register(Workspace)
class WorkspaceAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "created_at"]
    prepopulated_fields = {"slug": ["name"]}
    search_fields = ["name", "slug"]
    inlines = [MemberInline]


@admin.register(Member)
class MemberAdmin(admin.ModelAdmin):
    list_display = ["display_name", "kind", "role", "workspace", "user"]
    list_filter = ["kind", "role"]
    search_fields = ["display_name", "user__username", "workspace__name"]
    raw_id_fields = ["user"]
