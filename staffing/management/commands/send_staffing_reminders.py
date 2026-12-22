"""Management command that emails volunteers about duties that start soon or changed."""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from events.models import Event
from staffing.notices import send_settled_changes
from staffing.reminders import send_due_reminders


class Command(BaseCommand):
    """
    Send reminders for duties starting soon, and tell volunteers whose duties changed.

    Designed for periodic host cron execution (e.g. every 5 minutes). Safe to run repeatedly: each
    assignment is marked with ``reminder_sent_at`` when claimed so volunteers are reminded once, and
    a ``DutyNotice`` keeps what each volunteer was last told.
    """

    help = "Email volunteers whose duties start soon, or changed"

    def add_arguments(self, parser: CommandParser) -> None:
        """Add optional filtering and dry-run arguments."""
        parser.add_argument(
            "--event",
            default=None,
            help="Limit the emails to one active event by slug",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the emails that are due without sending or storing anything",
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """Send what is due and print a concise summary."""
        event_slug: str | None = options["event"]
        if event_slug is not None and not Event.objects.filter(slug=event_slug).exists():
            msg = f"No event with the slug {event_slug!r}."
            raise CommandError(msg)

        dry_run = bool(options["dry_run"])
        # Changes first: someone given a duty just now then reads "you have this duty" before "it
        # starts soon", and not the other way round.
        try:
            told = send_settled_changes(event_slug=event_slug, dry_run=dry_run)
        finally:
            # A reminder cannot wait for the next run, so it goes out even if the changes failed.
            summary = send_due_reminders(event_slug=event_slug, dry_run=dry_run)
        verb = "Would send" if dry_run else "Sent"
        self.stdout.write(
            f"{verb} {summary.sent} reminder(s) "
            f"(checked {summary.checked}, skipped {summary.skipped}, failed {summary.failed}).",
        )
        self.stdout.write(
            f"{verb} {told['sent']} notice(s) of changed duties "
            f"({told['waiting']} waiting, failed {told['failed']}).",
        )
