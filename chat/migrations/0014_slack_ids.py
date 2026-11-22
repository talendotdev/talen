"""
Slack-style IDs for messages (a `ts` timestamp, unique per conversation) and for canvases and
drawings (`public_id`, F…). Existing rows get them from here: messages from when they were
created (one microsecond later on a tie), documents at random.
"""

from django.db import migrations, models

import chat.ids


def backfill(apps, schema_editor):
    Message, Canvas, Drawing = (apps.get_model("chat", name) for name in ("Message", "Canvas", "Drawing"))
    last: dict[int, int] = {}
    batch = []
    for message in Message.objects.order_by("conversation_id", "created_at", "id").only("id", "conversation_id", "created_at"):
        micros = int(message.created_at.timestamp()) * 1_000_000 + message.created_at.microsecond
        micros = max(micros, last.get(message.conversation_id, 0) + 1)
        last[message.conversation_id] = micros
        message.ts = chat.ids.format_ts(micros)
        batch.append(message)
    Message.objects.bulk_update(batch, ["ts"], batch_size=1000)
    for model in (Canvas, Drawing):
        for doc in model.objects.all():
            doc.public_id = chat.ids.new_file_id()
            doc.save(update_fields=["public_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0013_tabs_and_uploads"),
    ]

    operations = [
        migrations.AddField(model_name="message", name="ts", field=models.CharField(editable=False, max_length=17, null=True)),
        migrations.AddField(model_name="canvas", name="public_id", field=models.CharField(editable=False, max_length=11, null=True)),
        migrations.AddField(model_name="drawing", name="public_id", field=models.CharField(editable=False, max_length=11, null=True)),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="message",
            name="ts",
            field=models.CharField(default=chat.ids.new_message_ts, editable=False, max_length=17),
        ),
        migrations.AlterField(
            model_name="canvas",
            name="public_id",
            field=models.CharField(default=chat.ids.new_file_id, editable=False, max_length=11, unique=True),
        ),
        migrations.AlterField(
            model_name="drawing",
            name="public_id",
            field=models.CharField(default=chat.ids.new_file_id, editable=False, max_length=11, unique=True),
        ),
        migrations.AddConstraint(
            model_name="message",
            constraint=models.UniqueConstraint(fields=("conversation", "ts"), name="one_message_per_ts"),
        ),
    ]
