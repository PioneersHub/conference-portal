"""Helpers shared by the staffing test modules (kept out of conftest so they can be imported)."""

from typing import TYPE_CHECKING, Protocol

from django.utils import timezone

from staffing.models import Wish


if TYPE_CHECKING:
    from datetime import datetime

    from staffing.duties import Duty
    from staffing.models import Shift, VolunteerProfile
    from talks.models import Room, Talk


def morning() -> datetime:
    """Return today at 10:00 so date resolution is stable and never straddles midnight."""
    return timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)


def rate(profile: VolunteerProfile, duty: Duty, level: int) -> Wish:
    """
    Store a level for one duty, as the menu on the cards once did.

    No page writes these any more, but stored ones still count, so the rules for them need tests.
    """
    wish, _created = Wish.objects.update_or_create(
        profile=profile,
        defaults={"level": level, "kind": ""},
        **duty.filter(),  # type: ignore[arg-type]
    )
    return wish


class TalkFactory(Protocol):
    """Signature of the ``make_talk`` fixture."""

    def __call__(
        self,
        title: str = ...,
        *,
        room: Room | None = ...,
        offset: int = ...,
        minutes: int = ...,
    ) -> Talk:
        """Create a talk starting ``offset`` minutes after 10:00 and lasting ``minutes``."""
        ...  # pragma: no cover


class ShiftFactory(Protocol):
    """Signature of the ``make_shift`` fixture."""

    def __call__(self, *, offset: int = ..., minutes: int = ..., slots: int = ...) -> Shift:
        """Create a reception shift starting ``offset`` minutes after 10:00."""
        ...  # pragma: no cover
