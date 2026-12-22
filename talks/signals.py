"""Signal handlers of the talks app."""

from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from talks.models import Speaker


@receiver(post_delete, sender=Speaker, dispatch_uid="talks.speaker_photo_deleted")
def delete_speaker_photo(instance: Speaker, **_kwargs: Any) -> None:
    """Delete our copy of a speaker's photo with the speaker: Django leaves the file behind."""
    name, storage = instance.photo.name, instance.photo.storage
    if name:
        transaction.on_commit(lambda: storage.delete(name))
