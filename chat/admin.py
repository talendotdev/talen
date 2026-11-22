from django.contrib import admin

from chat.models import Conversation, ConversationMember, Message


class ConversationMemberInline(admin.TabularInline):
    model = ConversationMember
    extra = 0
    raw_id_fields = ["member"]


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ["__str__", "kind", "workspace", "created_at"]
    list_filter = ["kind"]
    search_fields = ["name", "workspace__name"]
    raw_id_fields = ["created_by"]
    inlines = [ConversationMemberInline]


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ["id", "conversation", "author", "created_at", "parent"]
    search_fields = ["body"]
    raw_id_fields = ["conversation", "author", "parent"]
