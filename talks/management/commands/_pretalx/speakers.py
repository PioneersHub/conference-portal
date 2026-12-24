"""Speaker create/update helpers: single lookup and batch bulk operations."""

from typing import TYPE_CHECKING

from django.db import transaction

from talks.management.commands._pretalx.images import clear_speaker_cards
from talks.management.commands._pretalx.pretalx_models import State
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import MAX_IMAGE_URL_LENGTH, MAX_SPEAKER_NAME_LENGTH, Speaker
from talks.people import link_after_commit


if TYPE_CHECKING:
    from collections.abc import Sequence

    from events.models import Event
    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.pretalx_models import Submission, SubmissionSpeaker


# ------------------------------------------------------------------
# Field policy
# ------------------------------------------------------------------


def fit_name(name: str) -> str:
    """Return a speaker name as stored: cut to the column's length."""
    return name[:MAX_SPEAKER_NAME_LENGTH]


def fit_avatar(url: str) -> str:
    """
    Return an avatar URL as stored, or "" when it does not fit the column.

    A cut URL points nowhere, so a URL that is too long is dropped instead. PostgreSQL rejects an
    over-long value, and speakers are upserted in one batch before the per-talk savepoints, so one
    such URL used to abort the whole import.
    """
    return url if len(url) <= MAX_IMAGE_URL_LENGTH else ""


def stored_name(data: SubmissionSpeaker) -> str:
    """Return the name of *data* as the speaker table stores it."""
    return fit_name(data.name)


def stored_avatar(data: SubmissionSpeaker) -> str:
    """Return the avatar URL of *data* as the speaker table stores it."""
    return fit_avatar(data.avatar_url or "")


# ------------------------------------------------------------------
# Single speaker helpers
# ------------------------------------------------------------------


def get_or_create_speaker(
    speaker_data: SubmissionSpeaker,
    ctx: ImportContext,
) -> Speaker:
    """
    Return the :class:`~talks.models.Speaker` for *speaker_data*, creating it if needed.

    If the speaker already exists it is updated via :func:`maybe_update_speaker` (when flags allow).
    In ``--dry-run`` mode an unsaved instance is returned.
    """
    existing = Speaker.objects.filter(event=ctx.event_obj, pretalx_id=speaker_data.code).first()
    if existing:
        maybe_update_speaker(existing, speaker_data, ctx)
        return existing

    if ctx.dry_run:
        ctx.log(
            f"Would create speaker: {speaker_data.name} (dry run)",
            VerbosityLevel.DETAILED,
            "SUCCESS",
        )
        return Speaker(
            name=stored_name(speaker_data),
            biography=speaker_data.biography or "",
            avatar=stored_avatar(speaker_data),
            pretalx_id=speaker_data.code,
        )

    speaker = _build_speaker(speaker_data, ctx.event_obj)
    speaker.save()
    link_after_commit(ctx.event_obj, [speaker.pretalx_id])
    ctx.log(
        f"Created speaker: {speaker_data.name}",
        VerbosityLevel.DETAILED,
        "SUCCESS",
    )
    return speaker


def maybe_update_speaker(
    existing: Speaker,
    speaker_data: SubmissionSpeaker,
    ctx: ImportContext,
) -> None:
    """
    Update *existing* speaker when data differs and flags permit.

    No-ops when ``--no-update`` or ``--dry-run`` is active, or when the fields already match. Only
    the fields Pretalx owns are written, so an account an admin linked to the speaker meanwhile
    (``Speaker.user``) is kept, as the batch upsert keeps it.
    """
    if ctx.no_update:
        ctx.log(
            f"Skipping update for existing speaker: {speaker_data.name} (--no-update)",
            VerbosityLevel.DETAILED,
            "WARNING",
        )
        return

    if ctx.dry_run:
        return

    name = stored_name(speaker_data)
    bio = speaker_data.biography or ""
    avatar = stored_avatar(speaker_data)
    if existing.name == name and existing.biography == bio and existing.avatar == avatar:
        return

    existing.name = name
    existing.biography = bio
    existing.avatar = avatar
    existing.save(update_fields=["name", "biography", "avatar"])
    ctx.log(
        f"Updated speaker: {speaker_data.name}",
        VerbosityLevel.DETAILED,
        "SUCCESS",
    )


def collect_speakers_from_submissions(
    submissions: Sequence[Submission],
) -> dict[str, SubmissionSpeaker]:
    """
    Collect unique speakers from confirmed/accepted *submissions*.

    Returns a ``{pretalx_code: SubmissionSpeaker}`` mapping, deduplicating speakers that appear in
    multiple submissions.
    """
    speakers_data: dict[str, SubmissionSpeaker] = {}
    valid_states = {State.confirmed, State.accepted}
    for submission in submissions:
        if submission.state not in valid_states or not submission.speakers:
            continue
        for speaker in submission.speakers:
            speakers_data[speaker.code] = speaker
    return speakers_data


# ------------------------------------------------------------------
# Public entry-point
# ------------------------------------------------------------------


#: Speaker columns synced from Pretalx on every import. ``pretalx_id`` is the
#: conflict key, together with the event, and stays out of the update set.
_SPEAKER_UPDATE_FIELDS: tuple[str, ...] = ("name", "biography", "avatar")


def batch_create_or_update_speakers(
    submissions: Sequence[Submission],
    ctx: ImportContext,
) -> set[str]:
    """
    Upsert all speakers from confirmed/accepted *submissions* in a single statement.

    Uses Django 4.1+ ``bulk_create(update_conflicts=True)`` so the database performs an ``INSERT ...
    ON CONFLICT DO UPDATE`` keyed on the event and ``pretalx_id``: one round-trip whether the
    speaker is new or already present. With ``--no-update`` the call falls back to
    ``ignore_conflicts=True`` so existing rows are left untouched.

    Returns the set of ``pretalx_id`` values whose visual fields (name or avatar) changed as part of
    this upsert. Callers use this set to decide which talks' social-card images need regenerating.
    The cards showing the old name or avatar are cleared in the same transaction, so none of them
    outlives the change when this run skips images or fails before it reaches the talk. With ``--no-
    update`` the returned set is empty (no existing rows are touched).
    """
    speakers_data = collect_speakers_from_submissions(submissions)
    if not speakers_data:
        return set()

    event = ctx.event_obj
    rows = [_build_speaker(data, event) for data in speakers_data.values()]
    here = Speaker.objects.filter(event=event, pretalx_id__in=speakers_data)
    new = speakers_data.keys() - set(here.values_list("pretalx_id", flat=True))

    if ctx.no_update:
        with transaction.atomic():
            Speaker.objects.bulk_create(rows, ignore_conflicts=True)
            link_after_commit(event, new)
        ctx.log(
            f"Batch upserted up to {len(rows)} speakers (--no-update: existing left as-is)",
            VerbosityLevel.DETAILED,
            "SUCCESS",
        )
        return set()

    # Snapshot the existing visual fields BEFORE the upsert so we can spot avatar/name
    # changes. Done in one query keyed on the same pretalx_ids we're about to upsert.
    visual_changes = _detect_visual_changes(speakers_data, event)

    with transaction.atomic():
        Speaker.objects.bulk_create(
            rows,
            update_conflicts=True,
            update_fields=list(_SPEAKER_UPDATE_FIELDS),
            unique_fields=["event", "pretalx_id"],
        )
        clear_speaker_cards(event, visual_changes)
        link_after_commit(event, new)
    ctx.log(
        f"Batch upserted {len(rows)} speakers",
        VerbosityLevel.DETAILED,
        "SUCCESS",
    )
    if visual_changes:
        ctx.log(
            f"{len(visual_changes)} speaker(s) had name/avatar changes "
            "(affected talks will be re-rendered)",
            VerbosityLevel.DETAILED,
            "SUCCESS",
        )
    return visual_changes


def _detect_visual_changes(
    speakers_data: dict[str, SubmissionSpeaker],
    event: Event | None,
) -> set[str]:
    """Return the set of ``pretalx_id`` values whose stored name/avatar differs from Pretalx."""
    here = Speaker.objects.filter(event=event, pretalx_id__in=speakers_data.keys())
    existing = here.values_list(
        "pretalx_id",
        "name",
        "avatar",
    )
    changed: set[str] = set()
    for pretalx_id, current_name, current_avatar in existing:
        new = speakers_data[pretalx_id]
        if current_name != stored_name(new) or current_avatar != stored_avatar(new):
            changed.add(pretalx_id)
    return changed


# ------------------------------------------------------------------
# Internal helpers
# ------------------------------------------------------------------


def _build_speaker(data: SubmissionSpeaker, event: Event | None) -> Speaker:
    """Build a new (unsaved) Speaker from submission data."""
    return Speaker(
        name=stored_name(data),
        biography=data.biography or "",
        avatar=stored_avatar(data),
        pretalx_id=data.code,
        event=event,
    )
