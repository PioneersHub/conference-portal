"""Signal handlers of the talks app."""

from typing import Any

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from talks.management.commands._pretalx.avatars import forget_avatar
from talks.management.commands._pretalx.images import is_generated_card_name
from talks.models import Speaker, Talk
from talks.people import remove_needless_people


@receiver(post_delete, sender=Speaker, dispatch_uid="talks.speaker_photo_deleted")
def delete_speaker_photo(instance: Speaker, **_kwargs: Any) -> None:
    """Delete a speaker's photo with the speaker: Django leaves our copy of it behind."""
    for url in {instance.avatar, instance.photo_source}:
        forget_avatar(url)
    name, storage = instance.photo.name, instance.photo.storage
    if name:
        transaction.on_commit(lambda: storage.delete(name))


@receiver(post_delete, sender=Talk, dispatch_uid="talks.card_deleted")
def delete_social_card(instance: Talk, **_kwargs: Any) -> None:
    """
    Delete a talk's generated card with the talk.

    A signal, so that it covers the import, both ways to delete a talk in the admin, and an event
    that takes its talks with it.

    The web server would hand out the file forever. An uploaded image is kept: someone made it, and
    the talk may come back.
    """
    name, storage = instance.image.name or "", instance.image.storage
    if is_generated_card_name(name):
        transaction.on_commit(lambda: storage.delete(name))


@receiver(post_delete, sender=Speaker, dispatch_uid="talks.speaker_unlinked")
def remove_link_of_deleted_speaker(**_kwargs: Any) -> None:
    """
    Delete the person of a deleted speaker when no two profiles are left to link.

    Looks at the database, not at the deleted instance: that may have been loaded before the link.
    Waits for the commit, so that the deletion does not hold the lock on the links.
    """
    transaction.on_commit(remove_needless_people)
