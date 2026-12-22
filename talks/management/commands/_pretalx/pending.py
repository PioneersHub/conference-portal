"""
Detect-only support for the Pretalx importer.

Helpers that turn the per-submission diff into ``PendingPretalxChange`` rows without touching the
live ``Talk``/``Speaker`` graph. Used by the importer when ``--detect-only`` is set so admins can
review and apply changes from the admin UI on their own schedule.
"""

import datetime as dt
from typing import TYPE_CHECKING, Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from talks.management.commands._pretalx.rooms import keeps_stand_in_name
from talks.management.commands._pretalx.speakers import stored_avatar, stored_name
from talks.management.commands._pretalx.talks import (
    _diff_talk_fields,
    map_presentation_type,
)
from talks.models import PendingPretalxChange, Talk


if TYPE_CHECKING:
    from collections.abc import Callable

    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.pretalx_models import SubmissionSpeaker
    from talks.management.commands._pretalx.submission import SubmissionData


# ------------------------------------------------------------------
# Diff helpers
# ------------------------------------------------------------------


def _stored_biography(speaker: SubmissionSpeaker) -> str:
    return speaker.biography or ""


#: Speaker fields a detect run compares, each with how a direct import stores it from a
#: ``SubmissionSpeaker`` (``batch_create_or_update_speakers``). Comparing the raw Pretalx value
#: instead would report a cut name or a dropped avatar URL as a change on every run.
_SPEAKER_PROFILE_FIELDS: tuple[tuple[str, Callable[[SubmissionSpeaker], str]], ...] = (
    ("name", stored_name),
    ("biography", _stored_biography),
    ("avatar", stored_avatar),
)


def diff_speakers(
    talk: Talk | None,
    submission_speakers: list[SubmissionSpeaker],
) -> dict[str, list[dict[str, Any]]]:
    """
    Return how *talk*'s speakers differ from *submission_speakers*.

    Read-only: never touches the database. Output shape is ``{"added": [{"code", "name"}, ...],
    "removed": [{"code", "name"}, ...], "updated": [{"code", "name", "fields"}, ...]}``, with empty
    lists when nothing changed. "updated" holds the speakers on both sides whose profile changed,
    with ``fields`` as ``{field: {"old", "new"}}``; without it, a detect-only deployment never saw a
    speaker rename, a new biography or a new photo. *talk* may be ``None`` for the CREATE case
    (every speaker counts as "added").
    """
    current: dict[str, dict[str, str]] = {}
    if talk is not None and talk.pk is not None:
        for pretalx_id, *values in talk.speakers.values_list(
            "pretalx_id", *(field for field, _ in _SPEAKER_PROFILE_FIELDS)
        ):
            current[pretalx_id] = dict(
                zip((field for field, _ in _SPEAKER_PROFILE_FIELDS), values, strict=True)
            )
    new: dict[str, str] = {sp.code: sp.name for sp in submission_speakers}

    added = [{"code": code, "name": name} for code, name in new.items() if code not in current]
    removed = [
        {"code": code, "name": stored["name"]}
        for code, stored in current.items()
        if code not in new
    ]
    updated = [
        {"code": sp.code, "name": sp.name, "fields": changes}
        for sp in submission_speakers
        if sp.code in current and (changes := _speaker_changes(current[sp.code], sp))
    ]
    return {"added": added, "removed": removed, "updated": updated}


def _speaker_changes(
    stored: dict[str, str], speaker: SubmissionSpeaker
) -> dict[str, dict[str, str]]:
    """Return ``{field: {"old", "new"}}`` for each profile field Pretalx changed."""
    changes: dict[str, dict[str, str]] = {}
    for field, stored_value in _SPEAKER_PROFILE_FIELDS:
        fresh = stored_value(speaker)
        if (stored[field] or "") != fresh:
            changes[field] = {"old": stored[field] or "", "new": fresh}
    return changes


def serialize_field_diffs(
    talk: Talk,
    data: SubmissionData,
    ctx: ImportContext,
) -> dict[str, dict[str, Any]]:
    """
    Convert the dict returned by :func:`_diff_talk_fields` into JSON-friendly diffs.

    Output shape: ``{field_name: {"old": <value>, "new": <value>}}``. ``room`` and ``event`` are
    flattened to their string representation (slug or name) so the payload is safe to serialize. The
    ``room`` diff also carries ``old_pretalx_id`` / ``new_pretalx_id`` so apply can resolve and
    rename the room by its stable id.

    Read-only: ``_diff_talk_fields`` runs in detect mode, so room resolution never writes and the
    talk instance is never mutated.
    """
    fresh = _diff_talk_fields(talk, data, ctx)
    diffs: dict[str, dict[str, Any]] = {}
    for field, new_value in fresh.items():
        old_value = getattr(talk, field)
        entry: dict[str, Any] = {"old": _jsonify(old_value), "new": _jsonify(new_value)}
        if field == "room":
            entry["old_pretalx_id"] = getattr(old_value, "pretalx_id", None)
            entry["new_pretalx_id"] = data.pretalx_room_id
        diffs[field] = entry

    # A pure rename (Pretalx renamed the room the talk already sits in) leaves the talk's
    # room FK unchanged, so it never shows up in ``fresh``. Surface it explicitly so it is
    # reviewable in detect-only deployments instead of only applying on a direct sync.
    if "room" not in diffs:
        rename = _room_rename_diff(talk, data)
        if rename is not None:
            diffs["room"] = rename
    return diffs


def _room_rename_diff(talk: Talk, data: SubmissionData) -> dict[str, Any] | None:
    """
    Return a ``room`` diff when *talk*'s current room was renamed on Pretalx.

    A rename is detected when the talk's room carries the same stable Pretalx id as the incoming
    submission but a different name. A room that cannot have its Pretalx name, because another room
    of that name exists, is not a rename. Read-only.
    """
    current = talk.room
    if current is None or not data.room or data.pretalx_room_id is None:
        return None
    if (
        current.pretalx_id == data.pretalx_room_id
        and current.name != data.room
        and not keeps_stand_in_name(current, data.room)
    ):
        return {
            "old": current.name,
            "new": data.room,
            "old_pretalx_id": current.pretalx_id,
            "new_pretalx_id": data.pretalx_room_id,
        }
    return None


def build_submission_payload(
    data: SubmissionData,
    submission_speakers: list[SubmissionSpeaker],
    ctx: ImportContext,
) -> dict[str, Any]:
    """
    Return the JSON-serializable snapshot of *data*, used as the apply payload.

    The snapshot is self-contained: applying the pending change later does not require re-fetching
    Pretalx. The shape mirrors what :func:`~_pretalx.talks.create_talk` / ``update_talk`` consume.
    """
    return {
        "title": data.title,
        "abstract": data.abstract,
        "description": data.description,
        "start_time": data.start_time.isoformat() if data.start_time else None,
        "duration_seconds": int(data.duration.total_seconds()) if data.duration else None,
        "room": data.room,
        "room_pretalx_id": data.pretalx_room_id,
        "track": data.track,
        "submission_type": data.submission_type,
        "presentation_type": map_presentation_type(data.submission_type, data.code, ctx),
        "image_url": data.image_url,
        "pretalx_link": data.pretalx_link,
        "speakers": [
            {
                "code": sp.code,
                "name": stored_name(sp),
                "biography": _stored_biography(sp),
                "avatar_url": stored_avatar(sp),
            }
            for sp in submission_speakers
        ],
    }


# ------------------------------------------------------------------
# Upsert helpers
# ------------------------------------------------------------------


#: Fields whose change makes an already emailed row worth emailing again. ``pretalx_payload`` is
#: left out on purpose: it also carries details (avatar URLs, biographies) that are not part of the
#: reviewed diff, and a change there alone would only resend the same summary line.
_REVIEWED_FIELDS = ("kind", "field_diffs", "speaker_diffs")


def _find_open_change(event: Any, pretalx_code: str) -> PendingPretalxChange | None:
    """
    Return the single open (neither applied nor dismissed) row for the submission.

    The code is matched case-insensitively, like ``pretalx_code_q`` matches the talk itself. A
    VANISHED row stores the code as it appears in the talk's link, which may differ in case from the
    code Pretalx returns, and the row must still be found once the submission comes back.
    """
    return PendingPretalxChange.objects.filter(
        event=event,
        pretalx_code__iexact=pretalx_code,
        applied_at__isnull=True,
        dismissed_at__isnull=True,
    ).first()


def close_open_change(event: Any, pretalx_code: str) -> PendingPretalxChange | None:
    """
    Dismiss the open row for the submission, if any, because the importer found it obsolete.

    Called once a run sees that the local talk already matches Pretalx. A row left open past that
    point describes a state that no longer exists: a DELETE for a talk that was re-confirmed would
    delete a live talk with its ratings and staffing plan, and a CREATE for a talk a direct import
    already created would create a duplicate. The row is dismissed rather than deleted, with no
    user, so the admin list still shows what was detected and that the system closed it.

    Admin-dismissed rows for the submission are stamped ``resynced_at`` too. An admin dismissal
    only silences the diff the admin saw while it stays unchanged; once the talk was back in sync,
    the same diff showing up again is a new event and has to alert again.
    """
    change = _find_open_change(event, pretalx_code)
    if change is not None:
        change.mark_dismissed(user=None)
    PendingPretalxChange.objects.filter(
        event=event,
        pretalx_code__iexact=pretalx_code,
        dismissed_by_admin=True,
        resynced_at__isnull=True,
    ).update(resynced_at=timezone.now())
    return change


def _apply_updates(
    existing: PendingPretalxChange,
    values: dict[str, Any],
) -> PendingPretalxChange:
    """
    Refresh an existing open row in place with the latest diff/payload.

    When what an admin would review (the kind or the diffs) is different from before, the row is
    marked as not yet emailed, so the next digest reports it again. A plain re-detection of the same
    diff keeps its ``notified_at`` and so never triggers another email by itself.
    """
    if any(getattr(existing, field) != values[field] for field in _REVIEWED_FIELDS):
        existing.notified_at = None
    for field, value in values.items():
        setattr(existing, field, value)
    existing.save(update_fields=[*values, "notified_at", "last_detected_at"])
    return existing


def _find_matching_dismissed(
    event: Any,
    pretalx_code: str,
    values: dict[str, Any],
) -> PendingPretalxChange | None:
    """
    Return the latest admin-dismissed row for this submission if its reviewed diff still matches.

    A VANISHED warning can only be dismissed, never applied, and an admin may also dismiss an
    unwanted UPDATE/CREATE/DELETE to keep local data as-is. Without this check, the very next cron
    run creates a fresh open row with ``notified_at=None`` and emails the digest again. Only manual
    admin dismissals (``dismissed_by_admin``) suppress re-opening, and only until a run sees the
    talk back in sync (``resynced_at`` set by ``close_open_change``). System auto-closes mean the
    talk was in sync, so a later re-divergence alerts again.
    """
    latest = (
        PendingPretalxChange.objects.filter(
            event=event,
            pretalx_code__iexact=pretalx_code,
        )
        .order_by("-last_detected_at", "-pk")
        .first()
    )
    if (
        latest is not None
        and latest.dismissed_at is not None
        and latest.dismissed_by_admin
        and latest.resynced_at is None
        and all(getattr(latest, field) == values[field] for field in _REVIEWED_FIELDS)
    ):
        return latest
    return None


def record_pending_change(  # noqa: PLR0913
    *,
    event: Any,
    pretalx_code: str,
    kind: str,
    talk: Talk | None,
    field_diffs: dict[str, dict[str, Any]],
    speaker_diffs: dict[str, list[dict[str, Any]]],
    pretalx_payload: dict[str, Any],
) -> tuple[PendingPretalxChange, bool]:
    """
    Upsert an open ``PendingPretalxChange`` row for ``(event, pretalx_code)``.

    Returns ``(change, created)`` mirroring Django's ``get_or_create`` shape. When an open row
    already exists the existing record is updated in place. When the latest row was manually
    dismissed by an admin for the exact same reviewed diff, that dismissed row is returned without
    creating a duplicate; otherwise a fresh row is created so the audit trail of past decisions is
    preserved.

    The create is wrapped in a savepoint and guarded against the partial unique constraint: if a
    concurrent detect run (e.g. cron racing the admin "Check Pretalx now" button) inserts the open
    row between our lookup and insert, the ``IntegrityError`` is caught, the savepoint keeps the
    surrounding request transaction usable, and we fall back to updating the row the other run
    created.
    """
    values: dict[str, Any] = {
        "kind": kind,
        "talk": talk,
        "field_diffs": field_diffs,
        "speaker_diffs": speaker_diffs,
        "pretalx_payload": pretalx_payload,
    }

    existing = _find_open_change(event, pretalx_code)
    if existing is not None:
        return _apply_updates(existing, values), False

    dismissed = _find_matching_dismissed(event, pretalx_code, values)
    if dismissed is not None:
        return dismissed, False

    try:
        with transaction.atomic():
            change = PendingPretalxChange.objects.create(
                event=event,
                pretalx_code=pretalx_code,
                **values,
            )
    except IntegrityError:
        # Lost the race: another run created the open row first. Update it instead.
        existing = _find_open_change(event, pretalx_code)
        if existing is None:
            raise
        return _apply_updates(existing, values), False
    return change, True


# ------------------------------------------------------------------
# Private helpers
# ------------------------------------------------------------------


def _jsonify(value: Any) -> Any:
    """
    Coerce a model-field value into something JSONField can store.

    Datetimes get ``.isoformat()``; timedeltas become integer seconds; FK instances render as their
    string repr (``Room.__str__`` is the room name, ``Event.__str__`` is the slug). Anything else
    passes through.
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return int(value.total_seconds())
    # Django model instances are not JSON-friendly; render to string.
    if hasattr(value, "_meta") and hasattr(value, "pk"):
        return str(value)
    return value
