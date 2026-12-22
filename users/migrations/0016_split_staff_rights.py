"""
Keep everyone's rights now that volunteering and moderating are two of them.

Being staff for an event meant both until now, so everyone who has it also becomes a moderator there.
Discord roles never take these rights away, because they did not give them. So an administrator has
to remove the moderators that should only volunteer, by hand.

Staff status goes away for everyone it is useless to. It only opens the admin site, which shows
nothing without a permission or a group, and Discord roles handed it out to people who needed the
rights above instead.
"""

from django.db import migrations


def forwards(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Copy the staff events to the moderated ones, and clear staff status that opens nothing."""
    del schema_editor
    user_model = apps.get_model("users", "CustomUser")
    staff = user_model.staff_events.through.objects.values_list("customuser_id", "event_id")
    moderators = user_model.moderated_events.through
    moderators.objects.bulk_create(
        [moderators(customuser_id=user_id, event_id=event_id) for user_id, event_id in staff],
        ignore_conflicts=True,
    )
    user_model.objects.filter(
        is_staff=True, is_superuser=False, groups=None, user_permissions=None
    ).update(is_staff=False)


class Migration(migrations.Migration):
    """Data migration only; reversing it changes nothing."""

    dependencies = [("users", "0015_event_rights")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
