"""
Give every event its own speaker profiles, and link those of one person.

Until now somebody who used the same Pretalx account for two events had one row, with whatever the
last import wrote into it. That row stays with the newest event people can see, so its address keeps
working. Each other event gets a copy, which shows the same text until that event is imported again.
"""

from typing import Any

from django.core.files.base import ContentFile
from django.db import migrations


def _rank(event, has_visible_talk):  # type: ignore[no-untyped-def]
    """Order events so that the newest one where people can see the speaker comes last."""
    on_site = event.is_active and event.visibility != "hidden"
    return (on_site and has_visible_talk, on_site, event.year or 0, event.pk)


def _copy_photo(speaker, copied):  # type: ignore[no-untyped-def]
    """
    Return the name of a second file with the photo of *speaker*, or "" if there is none.

    Adds the new file to *copied*, because undoing the transaction does not remove files.
    """
    # A file of its own: the app deletes the old file when a profile gets another photo.
    name, storage = speaker.photo.name, speaker.photo.storage
    if not name or not storage.exists(name):
        return ""
    with storage.open(name) as file:
        copy = storage.save(name, ContentFile(file.read()))
    copied.append((storage, copy))
    return copy


def _split(apps, copied):  # type: ignore[no-untyped-def]
    """Set the event of each speaker, and copy those with talks at more than one."""
    speakers = apps.get_model("talks", "Speaker").objects
    person = apps.get_model("talks", "Person")
    talk_speakers = apps.get_model("talks", "Talk").speakers.through.objects
    events = apps.get_model("events", "Event").objects.in_bulk()

    # For each speaker the events, each with whether one of their talks there is visible.
    held: dict[int, dict[int, bool]] = {}
    talks = talk_speakers.values_list("speaker_id", "talk__event_id", "talk__hide")
    for speaker_id, event_id, hidden in talks:
        at = held.setdefault(speaker_id, {})
        at[event_id] = at.get(event_id, False) or not hidden

    for speaker in speakers.filter(pk__in=held, event=None):
        at = held[speaker.pk]
        ranked = sorted(at, key=lambda pk, at=at: _rank(events[pk], at[pk]), reverse=True)  # type: ignore[misc, no-untyped-call]
        newest, *others = (events[pk] for pk in ranked)
        speaker.event = newest
        if others and speaker.person_id is None:
            speaker.person = person.objects.create()
        speaker.save(update_fields=["event", "person"])
        original = speaker.pk
        for event in others:
            photo = _copy_photo(speaker, copied)  # type: ignore[no-untyped-call]
            copy = speakers.get(pk=original)
            copy.pk, copy.event, copy.photo = None, event, photo
            copy.photo_source = copy.photo_source if photo else ""
            copy.save(force_insert=True)
            talk_speakers.filter(speaker_id=original, talk__event_id=event.pk).update(
                speaker_id=copy.pk
            )


def forwards(apps, schema_editor):  # type: ignore[no-untyped-def]
    """Split the speakers, and leave no copied photo behind when that fails."""
    del schema_editor
    copied: list[tuple[Any, str]] = []
    try:
        _split(apps, copied)  # type: ignore[no-untyped-call]
    except BaseException:
        for storage, name in copied:
            storage.delete(name)
        raise


class Migration(migrations.Migration):
    """Data migration only. Going back leaves the copies, so 0053 can then not be undone."""

    dependencies = [("talks", "0053_speaker_event")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
