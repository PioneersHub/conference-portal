"""Management command that keeps our copies of the speaker photos up to date."""

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from events.models import Event
from talks.management.commands._event_scope import resolve_event
from talks.management.commands._pretalx.client import PretalxClient
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.events import split_pretalx_url
from talks.management.commands._pretalx.images import TalkImageGenerator
from talks.management.commands._pretalx.lock import event_import_lock
from talks.management.commands._pretalx.mixins import LoggingMixin
from talks.management.commands._pretalx.photos import (
    copy_speaker_photos,
    redraw_cards,
    refresh_photo_links,
)
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import Speaker


if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(LoggingMixin, BaseCommand):
    """Update the photo links from Pretalx, then copy the photos that are new or changed."""

    help = (
        "Update the speakers' photo links from Pretalx and keep a copy of each photo on this "
        "server. Changes nothing else, so it is safe for past events too."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        """Add command line arguments."""
        parser.add_argument(
            "--event-slug",
            default="",
            help="Only the speakers of this event. Default: every event with a Pretalx URL.",
        )
        parser.add_argument(
            "--no-refresh",
            action="store_true",
            help="Do not ask Pretalx for new links; copy the photos behind the stored ones.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Download every photo again, also where the copy is up to date.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report which links would change, without saving or downloading anything.",
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """
        Refresh the links event by event, then copy.

        A problem gives a non-zero exit.
        """
        event = resolve_event(options["event_slug"])
        problems = [] if options["no_refresh"] else self._refresh(event, options)

        if not options["dry_run"]:
            speakers = Speaker.objects.all()
            if event is not None:
                speakers = speakers.filter(talks__event=event).distinct()
            counts = copy_speaker_photos(speakers, force=options["force"])
            self.stdout.write(self.style.SUCCESS(f"Speaker photos: {counts}"))
            if counts.failed:
                problems.append(f"{counts.failed} photos could not be copied.")
        if problems:
            raise CommandError(" ".join(problems))

    def _refresh(self, event: Event | None, options: dict[str, Any]) -> list[str]:
        """Refresh the links of *event*, or of every event, and return what went wrong."""
        events = [event] if event else list(Event.objects.exclude(pretalx_url="").order_by("pk"))
        problems = []
        for current in events:
            try:
                self._refresh_event(current, options)
            except Exception as exc:  # noqa: BLE001  # one event must not stop the others
                problems.append(f"Could not refresh the links of '{current.slug}': {exc!s}")
        return problems

    def _refresh_event(self, event: Event, options: dict[str, Any]) -> None:
        """Take over the current photo links of one event and redraw the cards that show them."""
        if not event.pretalx_url:
            msg = "the event has no Pretalx URL."
            raise CommandError(msg)
        base_url, pretalx_slug = split_pretalx_url(event.pretalx_url)
        # The import writes the same column, so the two must not run at the same time.
        with event_import_lock(event.slug) as acquired:
            if not acquired:
                msg = "a Pretalx import of this event is running."
                raise CommandError(msg)
            with PretalxClient(settings.PRETALX_API_TOKEN, base_url) as client:
                submissions = client.submissions(pretalx_slug)
            changed = refresh_photo_links(event, submissions, dry_run=options["dry_run"])
            verb = "would change" if options["dry_run"] else "changed"
            self.stdout.write(f"{event.slug}: {len(changed)} photo links {verb}")
            if changed and not options["dry_run"]:
                self._redraw(changed, options)

    def _redraw(self, changed: list[Speaker], options: dict[str, Any]) -> None:
        """Redraw the social cards that show a photo whose link changed."""
        ctx = ImportContext(verbosity=VerbosityLevel(options["verbosity"]), log_fn=self._log)
        failed = redraw_cards(changed, TalkImageGenerator(), ctx)
        if failed:
            self.stderr.write(
                f"{failed} social cards could not be redrawn and were cleared. "
                "The next import of the event draws them."
            )
