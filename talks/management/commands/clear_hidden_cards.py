"""Management command that deletes the generated social cards of talks the public must not see."""

from typing import TYPE_CHECKING, Any

from django.core.management.base import BaseCommand
from django.db.models import Q

from events.models import Event
from talks.management.commands._event_scope import resolve_event
from talks.management.commands._pretalx.images import clear_generated_card
from talks.models import Talk


if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    """
    Delete the generated cards of hidden talks, and of talks in hidden or inactive events.

    The web server hands out a card to anyone who knows its address, whatever the portal shows. So
    run this after hiding or deactivating an event, whose card addresses may be known by then.
    """

    help = (
        "Delete the generated social cards of hidden talks and of talks in hidden or inactive "
        "events. The next import with images draws new ones, under new addresses."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add command line arguments."""
        parser.add_argument(
            "--event-slug",
            default="",
            help="Only the talks of this event. Default: every event.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many talks have such an image, without deleting anything.",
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
            return
        cleared, kept = 0, []
        for talk in talks.order_by("pk"):
            if clear_generated_card(talk):
                cleared += 1
            else:
                kept.append(talk.image.name or "")
        self.stdout.write(self.style.SUCCESS(f"Deleted {cleared} cards."))
        for name in kept:
            self.stdout.write(self.style.WARNING(f"Kept an image someone uploaded: {name}"))
