"""
Apply a previously detected :class:`~talks.models.PendingPretalxChange`.

Each pending row carries enough information to (re)create the change without re-fetching Pretalx:
``field_diffs`` holds the per-field "new" values for an UPDATE, ``pretalx_payload`` holds the full
snapshot for a CREATE. Applying the row mutates the local DB and flips ``applied_at`` so the same
change cannot be applied twice.
"""

import datetime as dt
from typing import TYPE_CHECKING, Any

from django.db import transaction

from talks.management.commands._pretalx.images import (
    clear_generated_card,
    clear_speaker_cards,
)
from talks.management.commands._pretalx.pending import _jsonify
from talks.management.commands._pretalx.rooms import resolve_or_create_room
from talks.management.commands._pretalx.speakers import fit_avatar, fit_name
from talks.models import (
    FAR_FUTURE,
    PendingPretalxChange,
    Speaker,
    Talk,
)
from talks.people import link_after_commit
from talks.utils import pretalx_code_q


if TYPE_CHECKING:
    from events.models import Event
    from users.models import CustomUser


#: Fields on ``Talk`` that the apply step is allowed to overwrite. ``room`` and
#: ``event`` are handled separately because they are foreign keys, not strings.
_DIRECT_TALK_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "abstract",
        "description",
        "track",
        "presentation_type",
        "external_image_url",
        "pretalx_link",
    },
)


#: Every ``Talk`` field the apply step writes.
_APPLIED_TALK_FIELDS = _DIRECT_TALK_FIELDS | {"start_time", "duration", "room"}


def apply_change(
    change: PendingPretalxChange,
    *,
    user: CustomUser | None = None,
) -> Talk | None:
    """
    Apply *change* to the local database and mark it applied.

    Returns the affected :class:`~talks.models.Talk` (or ``None`` for DELETE). Wrapped in a single
    transaction so a partial failure leaves nothing applied and the pending row untouched. A
    VANISHED row is a warning, not a change, so applying it raises and leaves it open. So does a
    DELETE for a talk that was hidden in the meantime.

    The row is locked and read again before the check. Two admins applying the same row at once, or
    a detect run refreshing it meanwhile, would otherwise each act on their own stale copy, and a
    CREATE applied twice makes two talks.
    """
    talk: Talk | None = None
    with transaction.atomic():
        change.refresh_from_db(from_queryset=PendingPretalxChange.objects.select_for_update())
        if not change.is_pending:
            msg = f"Pending change {change.pk} is already applied or dismissed."
            raise ValueError(msg)
        match change.kind:
            case PendingPretalxChange.Kind.CREATE:
                talk = _apply_create(change)
            case PendingPretalxChange.Kind.UPDATE:
                talk = _apply_update(change)
            case PendingPretalxChange.Kind.DELETE:
                _apply_delete(change)
            case PendingPretalxChange.Kind.VANISHED:
                # Pretalx usually cancels a talk rather than deleting it, so a missing submission
                # may be a glitch or a moved talk. Deleting or hiding it stays a manual decision.
                msg = (
                    f"Pending change {change.pk} only warns that talk {change.pretalx_code} is no "
                    "longer on Pretalx; there is nothing to apply. Edit, hide, or delete the talk "
                    "by hand if needed, then dismiss this change."
                )
                raise ValueError(msg)
            case _:
                msg = f"Unknown pending change kind: {change.kind!r}"
                raise ValueError(msg)
        change.mark_applied(user=user)
    return talk


# ------------------------------------------------------------------
# Per-kind apply helpers
# ------------------------------------------------------------------


def _apply_create(change: PendingPretalxChange) -> Talk:
    """
    Materialize a new ``Talk`` (and its speakers + room) from *change.pretalx_payload*.

    Refuses when the event already has a talk with this Pretalx code, for example because a direct
    import created it after the row was detected. Applying would otherwise create a duplicate.
    """
    if Talk.objects.filter(event=change.event).filter(pretalx_code_q(change.pretalx_code)).exists():
        msg = (
            f"Pending change {change.pk}: event {change.event} already has a talk with Pretalx "
            f"code {change.pretalx_code}. Dismiss this change instead."
        )
        raise ValueError(msg)
    payload: dict[str, Any] = change.pretalx_payload or {}
    room = resolve_or_create_room(
        payload.get("room", ""),
        event=change.event,
        pretalx_id=payload.get("room_pretalx_id"),
    )
    talk = Talk.objects.create(
        presentation_type=payload.get("presentation_type", Talk.PresentationType.TALK),
        title=payload.get("title", ""),
        abstract=payload.get("abstract", ""),
        description=payload.get("description", ""),
        start_time=_parse_datetime(payload.get("start_time")),
        duration=_parse_duration(payload.get("duration_seconds")),
        room=room,
        # Left empty, ``save()`` fills in the default for the presentation type.
        track=payload.get("track") or "",
        external_image_url=payload.get("image_url") or "",
        pretalx_link=payload.get("pretalx_link", ""),
        event=change.event,
    )
    _attach_speakers(talk, payload.get("speakers", []))
    return talk


#: Speaker profile fields that are rendered onto a talk's generated social card.
_VISUAL_SPEAKER_FIELDS: frozenset[str] = frozenset({"name", "avatar"})


def _has_visual_change(
    updated_fields: list[str],
    speaker_diffs: dict[str, list[dict[str, Any]]],
) -> bool:
    """Return ``True`` when the applied diff changes anything drawn on a social card."""
    if "title" in updated_fields:
        return True
    if speaker_diffs.get("added") or speaker_diffs.get("removed"):
        return True
    return any(
        _VISUAL_SPEAKER_FIELDS & set(sp.get("fields", ()))
        for sp in speaker_diffs.get("updated", [])
    )


def _apply_update(change: PendingPretalxChange) -> Talk:
    """
    Apply ``field_diffs`` and ``speaker_diffs`` onto *change.talk*.

    Only fields recorded in ``field_diffs`` are touched, so any manual local edits to *other* fields
    are preserved. When the diff alters text or speaker imagery shown on the generated social card,
    any stale unlocked generated card is cleared so the next import rebuilds it.

    Refuses when one of the recorded fields was edited here after the detection. The admin approved
    replacing the old value they were shown, not the newer one, and the next detect run shows that.
    """
    talk: Talk | None = change.talk
    if talk is None:
        msg = (
            f"PendingPretalxChange {change.pk} has no target talk; the row was "
            "likely deleted after detection. Re-run --detect-only to refresh."
        )
        raise ValueError(msg)

    if edited := _edited_since_detection(talk, change.field_diffs):
        msg = (
            f"Pending change {change.pk}: {', '.join(edited)} of this talk changed here after the "
            "detection. Check Pretalx again, then review the refreshed change."
        )
        raise ValueError(msg)

    updated_fields = _apply_field_diffs(talk, change.field_diffs)
    if updated_fields:
        talk.save(update_fields=[*updated_fields, "updated_at"])

    _sync_speakers(talk, change.speaker_diffs, change.pretalx_payload or {})
    if _has_visual_change(updated_fields, change.speaker_diffs):
        clear_generated_card(talk)
    return talk


def _apply_delete(change: PendingPretalxChange) -> None:
    """Delete the talk referenced by *change* (no-op if it has already been removed)."""
    if change.talk is None:
        return
    if change.talk.hide:
        # Detected before somebody hid the talk. The importer keeps hidden talks: once deleted, the
        # talk would come back visible as soon as Pretalx confirms the submission again.
        msg = (
            f"Pending change {change.pk} would delete talk {change.pretalx_code}, which is hidden "
            "now. Dismiss this change, or delete the talk by hand."
        )
        raise ValueError(msg)
    change.talk.delete()
    # The FK is ``on_delete=SET_NULL`` so the DB row now points at NULL, but the
    # in-memory ``change`` still references the (now unsaved) ``Talk`` object.
    # Clear it explicitly so the subsequent ``mark_applied`` save does not trip
    # Django's "unsaved related object" guard.
    change.talk = None


# ------------------------------------------------------------------
# Field / speaker plumbing
# ------------------------------------------------------------------


def _edited_since_detection(talk: Talk, field_diffs: dict[str, dict[str, Any]]) -> list[str]:
    """Return the fields of *field_diffs* that now hold neither the recorded old nor new value."""
    return [
        field
        for field, diff in field_diffs.items()
        if field in _APPLIED_TALK_FIELDS
        and "old" in diff
        and not _is_known_value(talk, field, diff)
    ]


def _is_known_value(talk: Talk, field: str, diff: dict[str, Any]) -> bool:
    """Return True when *field* of *talk* still has the old value of *diff*, or its new one."""
    current = getattr(talk, field)
    if field == "room":
        # By id where there is one: approving another talk's change may have renamed the room.
        room_id = getattr(current, "pretalx_id", None)
        if room_id is not None and room_id in (
            diff.get("old_pretalx_id"),
            diff.get("new_pretalx_id"),
        ):
            return True
    if field == "start_time":
        return current in (_parse_datetime(diff["old"]), _parse_datetime(diff.get("new")))
    # A missing value is stored as "" or null depending on the field.
    return (_jsonify(current) or None) in (diff["old"] or None, diff.get("new") or None)


def _apply_field_diffs(
    talk: Talk,
    field_diffs: dict[str, dict[str, Any]],
) -> list[str]:
    """Write each diff's ``new`` value onto *talk* and return the list of touched fields."""
    updated: list[str] = []
    for field, diff in field_diffs.items():
        new_value = diff.get("new")
        if field in _DIRECT_TALK_FIELDS:
            setattr(talk, field, new_value if new_value is not None else "")
            updated.append(field)
        elif field == "start_time":
            talk.start_time = _parse_datetime(new_value)
            updated.append(field)
        elif field == "duration":
            talk.duration = _parse_duration(new_value)
            updated.append(field)
        elif field == "room":
            # Resolve within the talk's event, by stable id when the diff carries one
            # (old rows won't), so a rename updates the existing row in place.
            talk.room = resolve_or_create_room(
                new_value or "",
                event=talk.event,
                pretalx_id=diff.get("new_pretalx_id"),
            )
            updated.append(field)
        # ``event`` diffs are deliberately ignored: the pending row already has a
        # FK to the event, and re-pointing a Talk at a different Event mid-conference
        # is risky. Re-create the talk under the new event instead.
    return updated


def _sync_speakers(
    talk: Talk,
    speaker_diffs: dict[str, list[dict[str, Any]]],
    payload: dict[str, Any],
) -> None:
    """
    Add new speakers, remove dropped ones, and bring changed speaker profiles up to date.

    The profile comes from the payload snapshot, so it matches what was detected even if Pretalx has
    moved on since.
    """
    added = speaker_diffs.get("added", [])
    removed = speaker_diffs.get("removed", [])
    updated = speaker_diffs.get("updated", [])
    if not added and not removed and not updated:
        return

    speakers_lookup = {sp["code"]: sp for sp in payload.get("speakers", []) if "code" in sp}

    for sp in added:
        talk.speakers.add(_upsert_speaker(talk.event, speakers_lookup.get(sp["code"], sp)))

    for sp in updated:
        _upsert_speaker(talk.event, speakers_lookup.get(sp["code"], sp))

    # A speaker who stays has the profile of this event by now, so one of another event goes.
    staying = {*speakers_lookup, *(sp["code"] for sp in added)}
    talk.speakers.remove(*talk.speakers.filter(pretalx_id__in=staying).exclude(event=talk.event))

    if removed:
        codes_to_remove = [sp["code"] for sp in removed if sp.get("code") not in {None, *staying}]
        to_drop = talk.speakers.filter(pretalx_id__in=codes_to_remove)
        talk.speakers.remove(*to_drop)


def _attach_speakers(talk: Talk, speakers: list[dict[str, Any]]) -> None:
    """Resolve or create each speaker in *speakers* and attach to *talk*."""
    for sp in speakers:
        if sp.get("code"):
            talk.speakers.add(_upsert_speaker(talk.event, sp))


def _upsert_speaker(event: Event, snapshot: dict[str, Any]) -> Speaker:
    """
    Return the profile at *event* for *snapshot*, created or brought up to date from it.

    Updating an existing speaker matches the direct import, which writes the profile on every run.
    ``get_or_create`` here left a speaker who already existed with an old name or photo. The values
    are fitted to the columns again: a row detected before the payload was fitted holds them raw,
    and PostgreSQL rejects a value too long for its column.

    A new name or avatar also clears the cards of the speaker's other talks. Their own pending rows
    close by themselves once the profile matches, so nothing else would refresh those cards.
    """
    code = snapshot["code"]
    here = Speaker.objects.filter(event=event, pretalx_id=code)
    before = here.values_list("name", "avatar").first()
    speaker, created = Speaker.objects.update_or_create(
        event=event,
        pretalx_id=code,
        defaults={
            "name": fit_name(snapshot.get("name") or ""),
            "biography": snapshot.get("biography") or "",
            "avatar": fit_avatar(snapshot.get("avatar_url") or ""),
        },
    )
    if before is not None and before != (speaker.name, speaker.avatar):
        clear_speaker_cards(event, [code])
    if created:
        link_after_commit(event, [code])
    return speaker


# ------------------------------------------------------------------
# Parsing helpers
# ------------------------------------------------------------------


def _parse_datetime(value: Any) -> dt.datetime:
    """Parse an ISO datetime string back to ``datetime``; fall back to ``FAR_FUTURE``."""
    if not value:
        return FAR_FUTURE
    if isinstance(value, dt.datetime):
        return value
    return dt.datetime.fromisoformat(value)


def _parse_duration(value: Any) -> dt.timedelta:
    """Parse stored integer seconds back to a ``timedelta``; ``None`` becomes zero."""
    if value is None:
        return dt.timedelta()
    if isinstance(value, dt.timedelta):
        return value
    return dt.timedelta(seconds=int(value))
