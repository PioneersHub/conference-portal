"""Management command that deletes the generated social cards the public must not see."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from events.models import Event
from talks.management.commands._event_scope import resolve_event
from talks.management.commands._pretalx.images import clear_generated_card, is_generated_card_name
from talks.models import Talk


if TYPE_CHECKING:
    from argparse import ArgumentParser


_FOLDER: Final = "talk_images"

#: An import writes the file of a card before it saves the talk, so a fresh file may still get one.
_MIN_AGE: Final = timedelta(hours=1)


def _is_old(name: str) -> bool:
    """Return whether *name* is too old to belong to a running import."""
    try:
        return default_storage.get_modified_time(name) < timezone.now() - _MIN_AGE
    except FileNotFoundError:  # Somebody else has just deleted it.
        return False


def _unused_cards(event: Event | None) -> list[str]:
    """Return the generated card files that no talk shows any more, of *event* or of all events."""
    if event is not None:
        folders = [f"{_FOLDER}/{event.slug}"]
    elif default_storage.exists(_FOLDER):
        folders = [_FOLDER, *(f"{_FOLDER}/{name}" for name in default_storage.listdir(_FOLDER)[0])]
    else:
        folders = []
    files = [
        f"{folder}/{name}"
        for folder in folders
        if default_storage.exists(folder)
        for name in default_storage.listdir(folder)[1]
        if is_generated_card_name(name)
    ]
    # Asked after the files were listed, so a card that an import adds meanwhile is not missed.
    used = set(Talk.objects.exclude(image=None).values_list("image", flat=True))
    return [name for name in files if name not in used and _is_old(name)]


class Command(BaseCommand):
    """
    Delete the generated cards of everything out of public view, and those that no talk uses.

    The web server hands out a card to anyone who knows its address, whatever the portal shows. So
    run this after hiding or deactivating an event, whose card addresses may be known by then.
    """

    help = (
        "Delete the generated social cards of hidden talks and of talks in hidden or inactive "
        "events, and card files that no talk uses any more. The next import with images draws new "
        "ones, under new addresses."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add command line arguments."""
        parser.add_argument(
            "--event-slug",
            default="",
            help="Only the talks and the card folder of this event. Default: every event.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many images and unused files there are, without deleting anything.",
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """Clear the cards, and name the images that were left because someone chose them."""
        talks = Talk.objects.exclude(image="").exclude(image=None)
        talks = talks.filter(
            Q(hide=True) | Q(event__visibility=Event.Visibility.HIDDEN) | Q(event__is_active=False)
        )
        event = resolve_event(options["event_slug"])
        if event is not None:
            talks = talks.filter(event=event)

        if options["dry_run"]:
            self.stdout.write(f"{talks.count()} talks out of public view have an image.")
            self.stdout.write(f"{len(_unused_cards(event))} card files belong to no talk.")
            return
        # Before the loop below, whose files only go once the transaction commits.
        unused = _unused_cards(event)
        cleared, kept = 0, []
        for talk in talks.order_by("pk"):
            if clear_generated_card(talk):
                cleared += 1
            else:
                kept.append(talk.image.name or "")
        for name in unused:
            default_storage.delete(name)
        self.stdout.write(
            self.style.SUCCESS(f"Deleted {cleared} cards and {len(unused)} unused files.")
        )
        for name in kept:
            self.stdout.write(self.style.WARNING(f"Kept an image someone uploaded: {name}"))
