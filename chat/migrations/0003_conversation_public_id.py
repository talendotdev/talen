from django.db import migrations, models

from chat.ids import new_conversation_id


def fill_public_ids(apps, schema_editor):
    Conversation = apps.get_model("chat", "Conversation")
    for conversation in Conversation.objects.filter(public_id__isnull=True):
        conversation.public_id = new_conversation_id(conversation.kind)
        conversation.save(update_fields=["public_id"])


class Migration(migrations.Migration):
    dependencies = [("chat", "0002_general_for_existing_workspaces")]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="public_id",
            field=models.CharField(editable=False, max_length=11, null=True),
        ),
        migrations.RunPython(fill_public_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="conversation",
            name="public_id",
            field=models.CharField(editable=False, max_length=11, unique=True),
        ),
    ]
