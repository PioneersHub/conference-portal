"""Management command that runs the automatic staff allocation for one event."""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from events.models import Event
from staffing import allocation, notices
from staffing.models import AllocationRun
from talks.models import Room
from talks.utils import parse_iso_date


class Command(BaseCommand):
    """
    Compute the staffing plan of an event, and apply it when asked to.

    Does the same as the allocation page. Without ``--apply`` the plan is stored as a preview, which
    an administrator can still look at and apply on that page.
    """

    help = "Plan the staffing of an event from what its volunteers declared"

    def add_arguments(self, parser: CommandParser) -> None:
        """Add the command line arguments."""
        parser.add_argument("--event", required=True, help="Slug of the event to plan")
        parser.add_argument(
            "--mode",
            choices=AllocationRun.Mode.values,
            default=AllocationRun.Mode.FULL,
            help="full replaces unlocked automatic assignments, fill_gaps keeps everything",
        )
        parser.add_argument(
            "--effort",
            choices=sorted(allocation.EFFORTS),
            default="normal",
            help="How long to search for a better plan",
        )
        parser.add_argument(
            "--date",
            default=None,
            help="Limit the run to one day (YYYY-MM-DD); other days stay fixed",
        )
        parser.add_argument(
            "--room",
            default=None,
            help="Limit the run to one room name; other rooms stay fixed",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Assign the plan at once, and email the volunteers whose duties change",
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """Run the allocation and print what it did."""
        event = Event.objects.filter(slug=options["event"]).first()
        if event is None:
            msg = f"No event with the slug {options['event']!r}."
            raise CommandError(msg)

        scope = self._resolve_scope(event, options["date"], options["room"])

        # Through the same check as the allocation page, so a run from the command line never
        # computes alongside one started there.
        try:
            run = allocation.create_run(
                event,
                None,
                options["mode"],
                allocation.EFFORTS[options["effort"]],
                scope=scope,
            )
        except allocation.RunInProgressError as error:
            msg = (
                f"Run {error.run.pk} for {error.run.event.slug} is still being computed. "
                "Try again later."
            )
            raise CommandError(msg) from error
        allocation.execute_run(run.pk)
        run.refresh_from_db()
        if run.status == AllocationRun.Status.FAILED:
            raise CommandError(run.report.get("error", "The run failed."))

        report, proposal = run.report, run.proposal
        self.stdout.write(
            f"Run {run.pk} for {event.name}: {run.solver_status} in {run.seconds:.1f} s.\n"
            f"Fills {report['filled']} of {report['open_slots']} open spots "
            f"with {report['volunteers']} volunteers.\n"
            f"Adds {len(proposal['add'])}, removes {len(proposal['remove'])}, "
            f"keeps {len(proposal['keep'])}. "
            f"{len(report['unfilled'])} roles stay short, "
            f"{len(report['lost'])} requests are not granted.",
        )
        if options["apply"]:
            try:
                allocation.apply_run(run, None)
            except allocation.RunNotApplicableError as error:
                # The parentheses are not redundant: they join the two lines of text.
                msg = (  # NOSONAR
                    f"Run {run.pk} was not applied: the schedule, the assignments or what the "
                    "volunteers declared changed while it was computed. Run the command again."
                )
                raise CommandError(msg) from error
            self.stdout.write(self.style.SUCCESS("The plan is applied."))
            told = notices.send_changes(event)
            self.stdout.write(f"Emailed {told['sent']} volunteers, {told['failed']} failed.")
        else:
            self.stdout.write("Stored as a preview. Nothing is assigned yet.")

    @staticmethod
    def _resolve_scope(
        event: Event,
        raw_date: str | None,
        raw_room: str | None,
    ) -> allocation.AllocationScope:
        """Validate optional ``--date`` and ``--room`` CLI flags against *event*."""
        scope_date = None
        if raw_date is not None:
            scope_date = parse_iso_date(raw_date)
            if scope_date is None:
                msg = f"Invalid --date {raw_date!r}; expected YYYY-MM-DD."
                raise CommandError(msg)
        room_id = None
        if raw_room is not None:
            room = Room.objects.filter(event=event, name=raw_room).first()
            if room is None:
                msg = f"No room named {raw_room!r} in event {event.slug!r}."
                raise CommandError(msg)
            room_id = room.pk
        return allocation.AllocationScope(day=scope_date, room_id=room_id)
