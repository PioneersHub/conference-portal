"""Forms for the Open Spaces board."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from django import forms
from django.db.models import Max, Min
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Talk
from .models_open_spaces import (
    MAX_OPEN_SPACE_DESCRIPTION_LENGTH,
    MAX_OPEN_SPACE_LOCATION_LENGTH,
    MAX_OPEN_SPACE_TITLE_LENGTH,
    OpenSpaceSession,
)


if TYPE_CHECKING:
    from events.models import Event


# How far outside the programme a session may start. Wide enough for sprints and warm-up meetings.
_WINDOW_MARGIN = timedelta(days=7)
# The window either side of today for an event with neither scheduled talks nor a year.
_FALLBACK_WINDOW = timedelta(days=366)


def session_window(event: Event) -> tuple[datetime, datetime]:
    """
    Return the earliest and latest start time a session of *event* may have.

    An event has no dates of its own, so they come from its scheduled talks. Before the programme is
    imported the event's year has to do, and without a year the window is centred on today.
    """
    slots = (
        Talk.objects.filter(event=event)
        .scheduled()
        .aggregate(first=Min("start_time"), last=Max("end_time"))
    )
    if slots["first"] is not None:
        return slots["first"] - _WINDOW_MARGIN, slots["last"] + _WINDOW_MARGIN
    if event.year:
        year_start = timezone.make_aware(datetime(event.year, 1, 1))  # noqa: DTZ001
        year_end = timezone.make_aware(datetime(event.year + 1, 1, 1))  # noqa: DTZ001
        return year_start - _WINDOW_MARGIN, year_end + _WINDOW_MARGIN
    now = timezone.now()
    return now - _FALLBACK_WINDOW, now + _FALLBACK_WINDOW


class OpenSpaceSessionForm(forms.Form):
    """
    Validate a proposal for the board.

    Text over the limit is cut rather than refused. The page enforces the same limits while typing,
    but a browser submits each line break as two characters, so a full description could arrive
    slightly too long, and refusing it would lose the whole draft.
    """

    title = forms.CharField(
        error_messages={"required": _("Please enter a title for your session.")},
    )
    kind = forms.CharField(required=False)
    description = forms.CharField(required=False)
    room_or_location = forms.CharField(required=False)
    starts_at = forms.DateTimeField(
        required=False,
        error_messages={"invalid": _("Please enter a valid start date and time.")},
    )

    def __init__(self, *args: Any, event: Event, **kwargs: Any) -> None:
        """Remember the event, whose dates limit the start time."""
        super().__init__(*args, **kwargs)
        self.event = event

    def clean_title(self) -> str:
        """Cut the title to the column's length."""
        return str(self.cleaned_data["title"])[:MAX_OPEN_SPACE_TITLE_LENGTH]

    def clean_description(self) -> str:
        """Cut the description to the column's length."""
        return str(self.cleaned_data["description"])[:MAX_OPEN_SPACE_DESCRIPTION_LENGTH]

    def clean_room_or_location(self) -> str:
        """Cut the location to the column's length."""
        return str(self.cleaned_data["room_or_location"])[:MAX_OPEN_SPACE_LOCATION_LENGTH]

    def clean_kind(self) -> str:
        """Fall back to an open space when the format is missing or unknown."""
        kind = str(self.cleaned_data["kind"])
        return kind if kind in OpenSpaceSession.Kind.values else OpenSpaceSession.Kind.OPEN_SPACE

    def clean_starts_at(self) -> datetime | None:
        """
        Refuse a start time far away from the event.

        Besides being a typo, a date at either end of the calendar overflows when it is converted
        between time zones. Saving one was a 500, or it broke the board for everyone.
        """
        starts_at: datetime | None = self.cleaned_data["starts_at"]
        if starts_at is None:
            return None
        earliest, latest = session_window(self.event)
        if not earliest <= starts_at <= latest:
            raise forms.ValidationError(_("Please enter a valid start date and time."))
        return starts_at
