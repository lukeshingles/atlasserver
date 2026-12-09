"""Make the table of the attempts whose task was deleted before the record of their end.

Task.delete writes a row for a task that has the marker of an attempt (Task.attempt_open). The
task runner records the usage of the attempt from the row, and then it deletes the row; see
taskrunner.main.open_attempts and taskrunner.main.record_attempt_end.

This migration only changes the schema.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("forcephot", "0013_mark_complete_batches_emailed"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DeletedTaskAttempt",
            fields=[
                ("taskid", models.BigIntegerField(primary_key=True, serialize=False)),
                ("started", models.DateTimeField(null=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="deletedtaskattempts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
    ]
