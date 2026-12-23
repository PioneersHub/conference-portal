"""Signal handlers of the talks app."""

from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from talks.models import Speaker
from talks.people import remove_needless_people


@receiver(post_delete, sender=Speaker, dispatch_uid="talks.speaker_photo_deleted")
def delete_speaker_photo(instance: Speaker, **_kwargs: Any) -> None:
    """Delete our copy of a speaker's photo with the speaker: Django leaves the file behind."""
    name, storage = instance.photo.name, instance.photo.storage
    if name:
        transaction.on_commit(lambda: storage.delete(name))


@receiver(post_delete, sender=Speaker, dispatch_uid="talks.speaker_unlinked")
def remove_link_of_deleted_speaker(**_kwargs: Any) -> None:
    """
    Delete the person of a deleted speaker when no two profiles are left to link.

    Looks at the database, not at the deleted instance: that may have been loaded before the link.
    Waits for the commit, so that the deletion does not hold the lock on the links.
    """
    transaction.on_commit(remove_needless_people)
