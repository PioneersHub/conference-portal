"""
Let the same Pretalx account have a profile at each event; 0054 fills in the events.

After a rollback to the release before this one, the pages work, but its Pretalx import fails on
PostgreSQL: it relies on the code of a speaker being unique.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the event, and allow the same code twice."""

    dependencies = [
        ("events", "0014_manage_staffing"),
        ("talks", "0052_talk_image_path_length"),
    ]

    operations = [
        migrations.AddField(
            model_name="speaker",
            name="event",
            field=models.ForeignKey(
                blank=True,
                help_text="The event this profile is for",
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="speakers",
                to="events.event",
            ),
        ),
        migrations.AlterField(
            model_name="speaker",
            name="pretalx_id",
            field=models.CharField(
                help_text="Unique identifier for the speaker in the Pretalx system",
                max_length=50,
            ),
        ),
    ]
