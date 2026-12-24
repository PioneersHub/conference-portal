"""
Command mixins that compose with :class:`~django.core.management.base.BaseCommand`.

* :class:`LoggingMixin` -- structured, verbosity-aware logging.
* :class:`ProcessingMixin` -- turns submissions into Django ``Talk`` rows.
"""

# ruff: noqa: BLE001

import traceback
from typing import TYPE_CHECKING, Any, Literal

from django.db import transaction

from talks.management.commands._pretalx.avatars import prefetch_avatars_for_submissions
from talks.management.commands._pretalx.digest import maybe_send_digest
from talks.management.commands._pretalx.images import (
    clear_generated_card,
    image_is_older_than,
    latest_template_mtime,
)
from talks.management.commands._pretalx.pending import (
    build_submission_payload,
    close_open_change,
    diff_speakers,
    record_pending_change,
    serialize_field_diffs,
)
from talks.management.commands._pretalx.photos import copy_speaker_photos
from talks.management.commands._pretalx.pretalx_models import State
from talks.management.commands._pretalx.rooms import batch_create_rooms
from talks.management.commands._pretalx.speakers import (
    batch_create_or_update_speakers,
    collect_speakers_from_submissions,
)
from talks.management.commands._pretalx.submission import SubmissionData
from talks.management.commands._pretalx.talks import (
    add_speakers_to_talk,
    create_talk,
    find_talk_for_submission,
    update_talk,
)
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.management.commands._pretalx.validation import is_valid_submission
from talks.management.commands._pretalx.vanished import (
    find_vanished_creates,
    find_vanished_talks,
    listed_codes,
)
from talks.models import PendingPretalxChange, Speaker, Talk


if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.core.management.base import OutputWrapper
    from django.core.management.color import Style

    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.images import TalkImageGenerator
    from talks.management.commands._pretalx.pretalx_models import Submission, SubmissionSpeaker

#: A submission in any other state has no talk here.
_IMPORTED_STATES = (State.confirmed, State.accepted)

#: Keys used in the stats dict returned by :func:`_new_stats`.
type _StatKey = Literal[
    "total",
    "created",
    "updated",
    "unchanged",
    "detected",
    "deleted",
    "skipped",
    "failed",
    "cards_failed",
]

#: Result status returned by per-submission handlers.
type _ResultStatus = Literal[
    "created",
    "updated",
    "unchanged",
    "detected",
    "deleted",
    "skipped",
]


# ------------------------------------------------------------------
# Logging
# ------------------------------------------------------------------


class LoggingMixin:
    """
    Verbosity-aware logging for ``BaseCommand`` subclasses.

    Relies on ``stdout``, ``stderr``, and ``style`` attributes provided by
    :class:`~django.core.management.base.BaseCommand`.
    """

    stdout: OutputWrapper
    stderr: OutputWrapper
    style: Style

    def _log(
        self,
        message: str,
        verbosity: VerbosityLevel,
        min_level: VerbosityLevel,
        style: str | None = None,
    ) -> None:
        """
        Write *message* to stdout/stderr when *verbosity* >= *min_level*.

        Parameters
        ----------
        message:
            Text to log.
        verbosity:
            Current command verbosity (from ``ImportContext``).
        min_level:
            Minimum level at which the message is emitted.
        style:
            Optional Django style name (``"SUCCESS"``, ``"WARNING"``,
            ``"ERROR"``).  ``"ERROR"`` directs output to *stderr*.
        """
        if verbosity.value < min_level.value:
            return
        if style == "SUCCESS":
            self.stdout.write(self.style.SUCCESS(message))
        elif style == "WARNING":
            self.stdout.write(self.style.WARNING(message))
        elif style == "ERROR":
            self.stderr.write(self.style.ERROR(message))
        else:
            self.stdout.write(message)


# ------------------------------------------------------------------
# Submission processing
# ------------------------------------------------------------------


class ProcessingMixin(LoggingMixin):
    """
    Turn Pretalx submissions into Django :class:`~talks.models.Talk` rows.

    Expects the host ``Command.__init__`` to set ``_image_generator``.
    """

    _image_generator: TalkImageGenerator
    #: Pending rows created or refreshed during this run; used for the email digest.
    #: Populated by the detect-only handlers in :meth:`_detect_update` / ``_handle_new`` /
    #: ``_handle_cancelled`` so the digest reflects *this* run's diffs, not the full
    #: outstanding queue. Initialized fresh in :meth:`_process_submissions`.
    _detected_changes: list[PendingPretalxChange] = []  # noqa: RUF012
    #: ``pretalx_id`` set of speakers whose name/avatar changed during this import run.
    #: Populated by :meth:`_process_submissions` from
    #: :func:`~_pretalx.speakers.batch_create_or_update_speakers` and consulted by
    #: :meth:`_handle_existing` to decide when an "unchanged" talk still needs a fresh
    #: social card. Defaults to ``frozenset()`` so direct ``_handle_existing`` callers
    #: (notably the unit tests) do not need to populate it.
    _speakers_with_visual_change: frozenset[str] = frozenset()
    #: Latest mtime (epoch seconds) across the event's social-card template PNGs.
    #: ``None`` means "no templates / nothing to compare against". Set per
    #: :meth:`_process_submissions` call.
    _template_mtime: float | None = None
    #: Talk whose card has to be drawn once its own transaction is committed.
    _card_due: Talk | None = None
    #: Cards that could not be drawn in this run. Their talks were imported all the same.
    _failed_cards: int = 0

    def _process_submissions(
        self,
        submissions: Sequence[Submission],
        ctx: ImportContext,
        *,
        unparsable_codes: Sequence[str] | None = None,
    ) -> dict[_StatKey, int]:
        """
        Import every submission: validate, create/update/delete talks, generate images.

        Return the run's counters, so the caller can turn failed talks into a non-zero exit.

        Pass *unparsable_codes* (the client's list, possibly empty) only when *submissions* is the
        complete live list for the event. Only then are talks missing from it flagged as vanished;
        the default ``None`` skips that check, so a caller with a partial list cannot flag every
        other talk. Each of these codes also counts as a failed submission: its talk was not synced.
        """
        unparsable = unparsable_codes or ()
        stats = _new_stats(len(submissions) + len(unparsable))
        stats["failed"] = len(unparsable)
        # Fresh per-run buffer so a re-run doesn't email last run's diffs.
        self._detected_changes = []
        self._failed_cards = 0

        self._log_mode_banners(ctx)
        if unparsable:
            ctx.log(
                f"Could not read {len(unparsable)} submission(s) from Pretalx: "
                f"{', '.join(unparsable)}. Their talks are left as they are",
                VerbosityLevel.NORMAL,
                "ERROR",
            )
        self._prefetch_avatars(submissions, ctx)
        self._run_bulk_upserts(submissions, ctx)
        # Cache the template mtime once so each talk can compare against it without
        # restating the filesystem repeatedly.
        self._template_mtime = latest_template_mtime(ctx)

        for idx, submission in enumerate(submissions):
            ctx.log(
                f"Processing {idx + 1}/{len(submissions)}: {submission.title}",
                VerbosityLevel.DETAILED,
            )
            self._process_one_with_stats(submission, ctx, stats)
        stats["cards_failed"] = self._failed_cards

        ctx.log(
            f"Import complete: {stats['created']} created, {stats['updated']} updated, "
            f"{stats['unchanged']} unchanged, {stats['detected']} detected, "
            f"{stats['deleted']} deleted, {stats['skipped']} skipped, "
            f"{stats['failed']} failed, {stats['cards_failed']} cards failed, "
            f"{stats['total']} total",
            VerbosityLevel.NORMAL,
            "SUCCESS",
        )

        self._copy_speaker_photos(submissions, ctx)
        self._flag_vanished_talks(submissions, unparsable_codes, ctx)

        # Not limited to detect-only: a direct import records vanished talks too, and an admin
        # should hear about those. The digest itself only goes out for rows not emailed before.
        if not ctx.dry_run and maybe_send_digest(self._detected_changes, ctx):
            ctx.log(
                f"Sent Pretalx digest for {len(self._detected_changes)} change(s)",
                VerbosityLevel.NORMAL,
                "SUCCESS",
            )
        return stats

    @staticmethod
    def _copy_speaker_photos(submissions: Sequence[Submission], ctx: ImportContext) -> None:
        """
        Copy the photos of the imported speakers to our server, where that is still to do.

        Skipped in the modes that download no photos (see :meth:`_prefetch_avatars`) and with
        ``--skip-images``. A photo that cannot be copied is no reason to fail the import: the pages
        show the one on Pretalx until a later run succeeds.
        """
        if ctx.no_avatars or ctx.skip_images or ctx.dry_run or ctx.detect_only:
            return
        codes = collect_speakers_from_submissions(submissions)
        try:
            speakers = Speaker.objects.filter(event=ctx.event_obj, pretalx_id__in=codes)
            counts = copy_speaker_photos(speakers)
        except Exception as exc:
            ctx.log(f"Copying speaker photos failed: {exc!s}", VerbosityLevel.NORMAL, "WARNING")
            return
        ctx.log(f"Speaker photos: {counts}", VerbosityLevel.NORMAL)

    def _flag_vanished_talks(
        self,
        submissions: Sequence[Submission],
        unparsable_codes: Sequence[str] | None,
        ctx: ImportContext,
    ) -> None:
        """
        Warn about local talks that Pretalx no longer returns, without touching the talks.

        Each one is logged and, outside a dry run, recorded as a VANISHED pending change, so it
        shows up in the admin queue and the digest. Re-running keeps refreshing the same open row.
        If the submission comes back, the normal per-submission handling closes or replaces it.

        An open CREATE row whose submission is gone has no talk to warn about. It is closed.
        """
        listed = listed_codes(submissions, unparsable_codes, ctx)
        if listed is None:
            return
        for talk in find_vanished_talks(listed, ctx):
            ctx.log(
                f"Talk '{talk.title}' ({talk.pretalx_code}) is no longer returned by Pretalx; "
                "left unchanged for an admin to review",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
            self._record_detected(
                ctx,
                pretalx_code=talk.pretalx_code,
                kind=PendingPretalxChange.Kind.VANISHED,
                talk=talk,
                field_diffs={},
                speaker_diffs={"added": [], "removed": []},
                pretalx_payload={"pretalx_link": talk.pretalx_link, "title": talk.title},
            )
        for change in find_vanished_creates(listed, ctx):
            ctx.log(
                f"New talk {change.pretalx_code} was waiting for review but is no longer returned "
                "by Pretalx; closing its pending change",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
            if not ctx.dry_run:
                close_open_change(ctx.event_obj, change.pretalx_code)

    def _record_detected(self, ctx: ImportContext, **change: Any) -> None:
        """
        Record a pending change for the admin queue and the digest, unless this is a dry run.

        ``--dry-run`` promises no database writes, also when it is combined with ``--detect-only``,
        so every pending row goes through here instead of calling ``record_pending_change`` itself.
        """
        if ctx.dry_run:
            return
        recorded, _ = record_pending_change(event=ctx.event_obj, **change)
        if recorded.is_pending:
            self._detected_changes.append(recorded)

    @staticmethod
    def _log_mode_banners(ctx: ImportContext) -> None:
        """Emit the warning banners for ``--dry-run`` / ``--detect-only`` / ``--no-update``."""
        if ctx.dry_run:
            ctx.log(
                "DRY RUN: No changes will be saved to the database",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
        if ctx.detect_only:
            ctx.log(
                "DETECT-ONLY: changes will be recorded as PendingPretalxChange rows only",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
        if ctx.no_update:
            ctx.log(
                "NO UPDATE: Existing talks and speakers will not be updated",
                VerbosityLevel.NORMAL,
                "WARNING",
            )

    @staticmethod
    def _prefetch_avatars(
        submissions: Sequence[Submission],
        ctx: ImportContext,
    ) -> None:
        """
        Best-effort avatar warm-up; failures here must not abort the import.

        Skipped under ``--dry-run`` and ``--detect-only`` as well as ``--no-avatars``. Neither of
        those two modes ever reaches ``TalkImageGenerator.generate`` (every handler returns before
        it), so the prefetch downloads one avatar per speaker and writes them all to disk for an
        image that is never drawn. That matters most for the admin's "Check Pretalx now" button,
        which runs detect-only synchronously inside a web request.

        The cache is on disk, so a later real import warms it then instead of losing anything.
        """
        if ctx.no_avatars or ctx.dry_run or ctx.detect_only:
            return
        try:
            prefetch_avatars_for_submissions(submissions, ctx)
        except Exception as exc:
            ctx.log(
                f"Avatar prefetch failed (continuing without cache): {exc!s}",
                VerbosityLevel.DETAILED,
                "WARNING",
            )

    def _run_bulk_upserts(
        self,
        submissions: Sequence[Submission],
        ctx: ImportContext,
    ) -> None:
        """
        Pre-create rooms and upsert speakers in bulk.

        Skipped under ``--dry-run`` and ``--detect-only``: both modes must leave the Speaker/Room
        tables untouched. Also records which speakers had a visual change so the per-talk loop can
        decide on image regeneration.
        """
        if ctx.dry_run or ctx.detect_only:
            self._speakers_with_visual_change = frozenset()
            return
        batch_create_rooms(submissions, ctx)
        self._speakers_with_visual_change = frozenset(
            batch_create_or_update_speakers(submissions, ctx),
        )

    def _process_one_with_stats(
        self,
        submission: Submission,
        ctx: ImportContext,
        stats: dict[_StatKey, int],
    ) -> None:
        """Run a single submission through the pipeline and update *stats* in place."""
        try:
            # Only a submission that is to be imported has to be complete. A withdrawn one often
            # lost its speakers, and checking it here would keep its talk online.
            if submission.state in _IMPORTED_STATES and not is_valid_submission(submission, ctx):
                stats["skipped"] += 1
                return
            stats[self._process_single_submission(submission, ctx)] += 1
        except Exception as exc:
            stats["failed"] += 1
            ctx.log(
                f"Error processing submission {submission.code}: {exc!s}",
                VerbosityLevel.NORMAL,
                "ERROR",
            )
            if ctx.verbosity.value >= VerbosityLevel.DEBUG.value:
                self.stderr.write(traceback.format_exc())

    # ------------------------------------------------------------------
    # Single submission processing
    # ------------------------------------------------------------------

    def _process_single_submission(
        self,
        submission: Submission,
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Sync the talk of a single submission, then draw its social card if it needs one.

        The talk has one savepoint of its own. A failure halfway (a talk created but its speakers
        not linked) rolls back that talk alone instead of leaving it half-written. Inside the
        admin's "Check Pretalx now" request (ATOMIC_REQUESTS) it also keeps one database error from
        aborting the outer transaction, which on PostgreSQL failed every later submission with
        InFailedSqlTransaction.

        The card comes after that savepoint. It needs a template, a font and the network, and none
        of those being missing is a reason to lose the talk.
        """
        with transaction.atomic():
            result = self._sync_submission(submission, ctx)
        if self._card_due is not None:
            self._draw_card(self._card_due, ctx)
        return result

    def _draw_card(self, talk: Talk, ctx: ImportContext) -> None:
        """Draw *talk*'s social card, and count and log a failure instead of raising it."""
        try:
            self._image_generator.generate(talk, ctx)
        except Exception as exc:
            self._failed_cards += 1
            ctx.log(
                f"Could not generate the social card of '{talk.title}' (the talk itself was "
                f"imported): {exc!s}",
                VerbosityLevel.NORMAL,
                "ERROR",
            )
            if ctx.verbosity.value >= VerbosityLevel.DEBUG.value:
                self.stderr.write(traceback.format_exc())

    def _sync_submission(
        self,
        submission: Submission,
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Route a single submission to the appropriate handler.

        Returns one of ``"created"``, ``"updated"``, ``"unchanged"``, ``"detected"``, ``"deleted"``,
        or ``"skipped"`` for stats tracking. When the local talk now agrees with Pretalx, any open
        pending change for the submission is closed as obsolete.
        """
        self._card_due = None
        data = SubmissionData(submission, ctx.pretalx_event_url)
        existing_talk = find_talk_for_submission(data, ctx)

        # Delete cancelled talks
        if submission.state not in _IMPORTED_STATES:
            result = self._handle_cancelled(existing_talk, data, ctx)
        # Update existing
        elif existing_talk:
            result = self._handle_existing(existing_talk, data, submission.speakers, ctx)
        # Create new
        else:
            result = self._handle_new(data, submission.speakers, ctx)

        if self._local_matches_pretalx(result, existing_talk, ctx):
            close_open_change(ctx.event_obj, data.code)
        return result

    @staticmethod
    def _local_matches_pretalx(
        result: _ResultStatus,
        existing_talk: Talk | None,
        ctx: ImportContext,
    ) -> bool:
        """
        Return True when, after this submission, the local talk agrees with Pretalx.

        That is the case after a direct-mode write (created, updated, deleted), when nothing
        differed (unchanged), and when a cancelled submission has no local talk to delete. It is not
        the case for a new detection, for ``--no-update`` (the talk was left as it was), or in a dry
        run, which writes nothing.
        """
        if ctx.dry_run:
            return False
        if result in ("created", "updated", "deleted", "unchanged"):
            return True
        return result == "skipped" and existing_talk is None and not ctx.no_update

    def _handle_cancelled(
        self,
        existing_talk: Talk | None,
        data: SubmissionData,
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Delete *existing_talk* when its submission is no longer confirmed/accepted.

        In ``--detect-only`` mode the delete is recorded as a pending change instead, so an admin
        can confirm it before the row disappears. With ``--no-update`` the talk stays, since that
        flag promises to leave existing talks alone.

        A hidden talk stays too. Only administrators see it anyway, and ``hide`` exists nowhere but
        in this row: once Pretalx confirmed the submission again, the talk would come back visible.
        """
        if not existing_talk:
            return "skipped"

        if ctx.no_update:
            ctx.log(
                f"Keeping talk {data.title}, no longer confirmed/accepted (--no-update)",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
            return "skipped"

        if existing_talk.hide:
            ctx.log(
                f"Keeping hidden talk {data.title}, no longer confirmed/accepted",
                VerbosityLevel.NORMAL,
                "WARNING",
            )
            if not ctx.dry_run:
                # A DELETE detected before the talk was hidden must not be applied any more.
                close_open_change(ctx.event_obj, data.code)
            return "skipped"

        if ctx.detect_only:
            self._record_detected(
                ctx,
                pretalx_code=data.code,
                kind=PendingPretalxChange.Kind.DELETE,
                talk=existing_talk,
                field_diffs={},
                speaker_diffs={"added": [], "removed": [], "updated": []},
                pretalx_payload={"pretalx_link": data.pretalx_link, "title": data.title},
            )
            ctx.log(
                f"DETECT: would delete talk {data.title}",
                VerbosityLevel.DETAILED,
                "WARNING",
            )
            return "detected"

        ctx.log(
            f"Talk {data.title} is no longer confirmed/accepted. Deleting",
            VerbosityLevel.NORMAL,
            "WARNING",
        )
        if not ctx.dry_run:
            existing_talk.delete()
        return "deleted"

    def _handle_existing(
        self,
        existing_talk: Talk,
        data: SubmissionData,
        speakers: list[SubmissionSpeaker],
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Sync *existing_talk* with fresh data.

        Returns ``"skipped"`` when ``--no-update`` is set, ``"unchanged"`` when the talk and
        speakers are already in sync with Pretalx, and ``"updated"`` otherwise.

        Image regeneration is triggered when *any* of these is true (and ``--skip-images`` is not
        set): the talk data or speaker set changed, ``--force-images`` was passed, a still-attached
        speaker's name/avatar changed earlier in this run, or a social-card template is newer than
        the current image. The return status reflects the data diff only: force-regen does not
        promote ``"unchanged"`` to ``"updated"``.

        A card that shows an old title or speaker list is cleared here, in the talk's transaction.
        With ``--skip-images``, or when drawing the new one fails, the next run then sees a missing
        card and draws it, instead of finding an unchanged talk with an outdated card.
        """
        if ctx.no_update:
            ctx.log(
                f"Skipping update for existing talk: {data.title}",
                VerbosityLevel.DETAILED,
                "WARNING",
            )
            return "skipped"

        if ctx.detect_only:
            return self._detect_update(existing_talk, data, speakers, ctx)

        on_card = _shown_on_card(existing_talk)
        changed = update_talk(existing_talk, data, speakers, ctx)
        if changed and not ctx.dry_run and _shown_on_card(existing_talk) != on_card:
            clear_generated_card(existing_talk)
        if not changed:
            ctx.log(
                f"No changes for existing talk: {data.title}",
                VerbosityLevel.DETAILED,
            )

        if not ctx.dry_run and self._needs_image_regen(
            existing_talk,
            ctx,
            data_changed=changed,
        ):
            self._card_due = existing_talk

        return "updated" if changed else "unchanged"

    def _detect_update(
        self,
        existing_talk: Talk,
        data: SubmissionData,
        speakers: list[SubmissionSpeaker],
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Record a would-be UPDATE on *existing_talk* as a pending change.

        Computes the field and speaker diffs read-only, drops a ``PendingPretalxChange`` row when
        anything actually changed, and reports ``"unchanged"`` otherwise. Never touches the Talk.
        """
        field_diffs = serialize_field_diffs(existing_talk, data, ctx)
        speaker_diffs = diff_speakers(existing_talk, speakers)
        if not field_diffs and not any(speaker_diffs.values()):
            ctx.log(
                f"No changes for existing talk: {data.title}",
                VerbosityLevel.DETAILED,
            )
            return "unchanged"

        self._record_detected(
            ctx,
            pretalx_code=data.code,
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=existing_talk,
            field_diffs=field_diffs,
            speaker_diffs=speaker_diffs,
            pretalx_payload=build_submission_payload(data, speakers, ctx),
        )
        ctx.log(
            f"DETECT: pending UPDATE for talk {data.title}",
            VerbosityLevel.DETAILED,
            "WARNING",
        )
        return "detected"

    def _needs_image_regen(
        self,
        talk: Talk,
        ctx: ImportContext,
        *,
        data_changed: bool,
    ) -> bool:
        """
        Decide whether *talk*'s social-card image needs to be (re)built.

        ``--skip-images`` and a locked image always win, the lock even over ``--force-images``,
        since someone chose that image on purpose. Otherwise regenerate when the talk data changed,
        on ``--force-images``, when any of the talk's speakers had a name/avatar change in this run,
        or when the current image is older than the latest social-card template PNG for the event.
        """
        if ctx.skip_images:
            return False
        if talk.image_locked:
            ctx.log(f"Image is locked - keeping it for: {talk.title}", VerbosityLevel.DEBUG)
            return False
        if data_changed or ctx.force_images:
            return True
        if self._speakers_with_visual_change:
            talk_speaker_ids = set(talk.speakers.values_list("pretalx_id", flat=True))
            if talk_speaker_ids & self._speakers_with_visual_change:
                ctx.log(
                    f"Speaker name/avatar changed - regenerating image for: {talk.title}",
                    VerbosityLevel.DETAILED,
                )
                return True
        if self._template_mtime is not None and image_is_older_than(
            talk,
            self._template_mtime,
        ):
            ctx.log(
                f"Template is newer than image - regenerating image for: {talk.title}",
                VerbosityLevel.DETAILED,
            )
            return True
        return False

    def _handle_new(
        self,
        data: SubmissionData,
        speakers: list[SubmissionSpeaker],
        ctx: ImportContext,
    ) -> _ResultStatus:
        """
        Create a new :class:`~talks.models.Talk`, attach its speakers, and ask for a card.

        In ``--detect-only`` mode the would-be CREATE lands in a pending row instead, so an admin
        can decide whether to import it.
        """
        if ctx.detect_only:
            self._record_detected(
                ctx,
                pretalx_code=data.code,
                kind=PendingPretalxChange.Kind.CREATE,
                talk=None,
                field_diffs={},
                speaker_diffs=diff_speakers(None, speakers),
                pretalx_payload=build_submission_payload(data, speakers, ctx),
            )
            ctx.log(
                f"DETECT: pending CREATE for new talk {data.title}",
                VerbosityLevel.DETAILED,
                "WARNING",
            )
            return "detected"

        ctx.log(
            f"Creating new talk: {data.title}",
            VerbosityLevel.DETAILED,
        )
        if not ctx.dry_run:
            talk = create_talk(data, ctx)
            add_speakers_to_talk(talk, speakers, ctx)
            if not ctx.skip_images:
                self._card_due = talk
        return "created"


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def _shown_on_card(talk: Talk) -> tuple[str, frozenset[str]]:
    """Return what *talk*'s social card shows and an import can change: title and speakers."""
    return talk.title, frozenset(talk.speakers.values_list("pretalx_id", flat=True))


def _new_stats(total: int) -> dict[_StatKey, int]:
    """Return a zero-initialized stats counter with *total* pre-filled."""
    return {
        "total": total,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "detected": 0,
        "deleted": 0,
        "skipped": 0,
        "failed": 0,
        "cards_failed": 0,
    }
