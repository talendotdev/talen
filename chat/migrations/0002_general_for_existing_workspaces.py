from django.db import migrations


def create_general(apps, schema_editor):
    """Workspaces created before the chat app existed get #general, with every existing member in it."""
    Workspace = apps.get_model("workspaces", "Workspace")
    Conversation = apps.get_model("chat", "Conversation")
    ConversationMember = apps.get_model("chat", "ConversationMember")
    for workspace in Workspace.objects.all():
        general, _ = Conversation.objects.get_or_create(
            workspace=workspace,
            kind="channel",
            name="general",
            defaults={"topic": "Workspace-wide announcements and chat"},
        )
        for member in workspace.members.all():
            ConversationMember.objects.get_or_create(conversation=general, member=member)


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0001_initial"),
        ("workspaces", "0001_initial"),
    ]

    operations = [migrations.RunPython(create_general, migrations.RunPython.noop)]
