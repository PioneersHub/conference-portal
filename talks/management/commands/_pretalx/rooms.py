"""Room helpers: find, create and rename the event's rooms to match Pretalx."""

from typing import TYPE_CHECKING

from django.db import transaction

from talks.management.commands._pretalx.pretalx_models import State
from talks.management.commands._pretalx.submission import SubmissionData
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import MAX_ROOM_NAME_LENGTH, Room


if TYPE_CHECKING:
    from collections.abc import Sequence

    from events.models import Event
    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.pretalx_models import Submission


def _find_room(event: Event | None, pretalx_id: int | None, name: str) -> Room | None:
    """
    Return the event's room for a Pretalx room, by id first and by name only for a row without id.

    A row with another Pretalx id is another room, whatever its name says. Two rooms whose names
    were swapped on Pretalx would otherwise each be taken for the other one.
    """
    room = Room.resolve_for_event(event=event, pretalx_id=pretalx_id, name=name)
    if room is None or pretalx_id is None or room.pretalx_id in (None, pretalx_id):
        return room
    return None


def _stand_in_name(room: Room, name: str) -> str:
    """Return the name *room* gets while another room of the event holds *name*."""
    suffix = f" (room {room.pk})"
    return f"{name[: MAX_ROOM_NAME_LENGTH - len(suffix)]}{suffix}"


def keeps_stand_in_name(room: Room, name: str) -> bool:
    """
    Return True when *room* should be called *name*, but Pretalx has two rooms of that name.

    Names are unique per event here, so one of the two keeps its stand-in name. Without this check
    the two rooms would take the name from each other on every run.
    """
    return (
        room.name == _stand_in_name(room, name)
        and Room.objects.filter(event=room.event, name=name).exclude(pk=room.pk).exists()
    )


def _free_name(
    event: Event | None, name: str, *, keep: Room | None, ctx: ImportContext | None
) -> None:
    """
    Give any other room of *event* called *name* a stand-in name, so that *keep* can have it.

    The names are unique per event, and the holder is a different room on Pretalx. If its name
    changed there too, as in a swap, it gets its new one when its own turn comes.
    """
    holder = Room.objects.filter(event=event, name=name).first()
    if holder is None or (keep is not None and holder.pk == keep.pk):
        return
    holder.name = _stand_in_name(holder, name)
    holder.save(update_fields=["name"])
    if ctx is not None:
        ctx.log(
            f"Room name {name!r} now belongs to another Pretalx room; "
            f"renamed the previous one to {holder.name!r}",
            VerbosityLevel.NORMAL,
            "WARNING",
        )


def resolve_or_create_room(
    room_name: str,
    *,
    event: Event | None,
    pretalx_id: int | None = None,
    ctx: ImportContext | None = None,
) -> Room | None:
    """
    Resolve (and if needed create) the event-scoped room, renaming in place on id match.

    Shared by direct import (:func:`get_or_create_room`) and pending-change apply
    (``apply._apply_create`` / ``apply._apply_field_diffs``) so both paths reconcile rooms with
    identical rules. Empty *room_name* returns ``None``.
    """
    if not room_name:
        return None

    # Freeing a name and taking it belong together.
    with transaction.atomic():
        existing = _find_room(event, pretalx_id, room_name)
        if existing is not None:
            _reconcile_existing_room(existing, room_name, pretalx_id, ctx)
            return existing

        _free_name(event, room_name, keep=None, ctx=ctx)
        room = Room.objects.create(
            event=event,
            pretalx_id=pretalx_id,
            name=room_name,
            description=f"Room imported from Pretalx: {room_name}",
        )
    if ctx is not None:
        ctx.log(f"Created room: {room_name}", VerbosityLevel.DETAILED, "SUCCESS")
    return room


# ------------------------------------------------------------------
# Single room helper
# ------------------------------------------------------------------


def get_or_create_room(
    room_name: str,
    ctx: ImportContext,
    *,
    pretalx_id: int | None = None,
) -> Room | None:
    """
    Return the event-scoped :class:`~talks.models.Room` for *room_name*, creating it if needed.

    Rooms are scoped to ``ctx.event_obj`` and matched by the stable ``(event, pretalx_id)`` first,
    then, for a row without an id, by ``(event, name)``. A room renamed on Pretalx is renamed IN
    PLACE (same row, so its streamings / slido_link / capacity and all Talk FKs stay attached) and a
    legacy row's ``pretalx_id`` is stamped on first sight. Returns ``None`` when *room_name* is
    empty.

    In ``--dry-run`` and ``--detect-only`` modes nothing is written: the matched row is returned
    UNCHANGED (no rename or stamp, since the rename is surfaced as a reviewable diff instead) or,
    brand-new room, an unsaved instance is returned.
    """
    if not room_name:
        return None

    if ctx.dry_run or ctx.detect_only:
        existing = _find_room(ctx.event_obj, pretalx_id, room_name)
        if existing is not None:
            return existing
        ctx.log(
            f"Would create room: {room_name} ({'dry run' if ctx.dry_run else 'detect-only'})",
            VerbosityLevel.DETAILED,
            "SUCCESS",
        )
        return Room(event=ctx.event_obj, pretalx_id=pretalx_id, name=room_name, description="")

    return resolve_or_create_room(
        room_name,
        event=ctx.event_obj,
        pretalx_id=pretalx_id,
        ctx=ctx,
    )


def _reconcile_existing_room(
    room: Room,
    name: str,
    pretalx_id: int | None,
    ctx: ImportContext | None = None,
) -> None:
    """
    Bring an existing room in line with Pretalx: rename in place and/or stamp the id.

    Write-path only (callers must guard on ``not (dry_run or detect_only)``). Renaming keeps the
    same row so streamings/talks/config stay attached.

    Stamping the id is collision-free without an extra check: we only reach the stamp branch when
    the lookup matched by name, which only happens after its ``(event, pretalx_id)`` lookup missed,
    so no other room in this event holds the id.
    """
    update_fields: list[str] = []
    if room.name != name and not keeps_stand_in_name(room, name):
        _free_name(room.event, name, keep=room, ctx=ctx)
        if ctx is not None:
            ctx.log(
                f"Renaming room {room.name!r} -> {name!r} (matched by Pretalx id {pretalx_id})",
                VerbosityLevel.DETAILED,
                "SUCCESS",
            )
        room.name = name
        update_fields.append("name")
    if pretalx_id is not None and room.pretalx_id is None:
        room.pretalx_id = pretalx_id
        update_fields.append("pretalx_id")
    if update_fields:
        room.save(update_fields=update_fields)


# ------------------------------------------------------------------
# Batch room creation
# ------------------------------------------------------------------


def batch_create_rooms(
    submissions: Sequence[Submission],
    ctx: ImportContext,
) -> None:
    """
    Create or rename the rooms of confirmed/accepted *submissions*, once per room of the event.

    Done before any talk is synced, so a set of rooms whose names moved around (a swap, a rotation)
    is settled as a whole. The per-talk ``get_or_create_room`` then finds every room as it should
    be. Skipped with ``--no-update``, which leaves existing rooms alone: the per-talk path creates
    the ones a new talk needs.
    """
    if ctx.no_update:
        return
    # Keyed by Pretalx id, so two Pretalx rooms of the same name stay two rooms. A dict keeps the
    # order and drops the repeats.
    rooms: dict[int | str, SubmissionData] = {}
    for submission in submissions:
        if submission.state not in (State.confirmed, State.accepted):
            continue
        data = SubmissionData(submission, ctx.pretalx_event_url)
        if data.room:
            rooms.setdefault(data.pretalx_room_id or data.room, data)

    with transaction.atomic():
        for data in rooms.values():
            resolve_or_create_room(
                data.room, event=ctx.event_obj, pretalx_id=data.pretalx_room_id, ctx=ctx
            )
