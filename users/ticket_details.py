"""
What a successful ticket validation tells us about the attendee, and how it lands on their account.

The validation API answers ``validate_email`` with ``valid`` alone unless asked for more through
``include``. We ask for the name, the ticket id, and the two flags that make someone event staff,
then copy what we got onto the user: the name into a blank display name, the ticket id into a
``Ticket`` row, and the flags into the rights at the event.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from django.core.exceptions import ValidationError

from users.models import MAX_DISPLAY_NAME_LENGTH, MAX_TICKET_ID_LENGTH, Ticket
from users.validators import validate_display_name


if TYPE_CHECKING:
    from events.models import Event
    from users.models import CustomUser


logger = structlog.get_logger(__name__)

# Both can take duties. Only organizers also moderate the Q&A: many volunteers keep time or work at
# the reception, and those who do moderate get that right from an administrator or from Discord.
_ORGANIZER_FLAG = "is_organizer"
STAFF_FLAGS = (_ORGANIZER_FLAG, "is_volunteer")

# What the validation API should return besides "valid". An older API that does not know the
# ``include`` field ignores it and answers with "valid" alone, which ``from_validation`` handles.
VALIDATION_API_INCLUDE = ["name", "ticket_id", *STAFF_FLAGS]


def _clean_name(value: object) -> str:
    """
    Return *value* as a usable display name, or "" if it is not one.

    The name is typed by whoever bought the ticket, so it goes through the same checks as a name
    typed on the profile page. Runs of whitespace are collapsed first, because a stray double space
    in a ticket form is no reason to show it publicly. A name that is too long or fails validation
    is dropped rather than cut, since half a name is worse than the email-based fallback.
    """
    if not isinstance(value, str):
        return ""
    name = " ".join(value.split())
    if len(name) > MAX_DISPLAY_NAME_LENGTH:
        return ""
    try:
        validate_display_name(name)
    except ValidationError:
        return ""
    return name


def _clean_ticket_id(value: object) -> str:
    """Return *value* as a ticket id that fits the ``Ticket`` model, or "" if it does not."""
    if not isinstance(value, str):
        return ""
    ticket_id = value.strip()
    return ticket_id if len(ticket_id) <= MAX_TICKET_ID_LENGTH else ""


@dataclass(frozen=True, slots=True)
class TicketDetails:
    """The parts of a validation API answer that we copy onto the account."""

    name: str = ""
    ticket_id: str = ""
    volunteers: bool = False
    moderates: bool = False

    @classmethod
    def from_validation(cls, data: dict[str, Any] | None) -> TicketDetails:
        """
        Read the details out of a validation API answer, dropping anything unusable.

        A flag counts only when it is literally ``true``: a truthy string such as "false" from a
        misbehaving API must not hand out moderation rights.
        """
        data = data or {}
        return cls(
            name=_clean_name(data.get("name")),
            ticket_id=_clean_ticket_id(data.get("ticket_id")),
            volunteers=any(data.get(flag) is True for flag in STAFF_FLAGS),
            moderates=data.get(_ORGANIZER_FLAG) is True,
        )

    def apply(self, user: CustomUser, event: Event | None) -> None:
        """
        Copy the details onto *user*, for the ticket they just validated for *event*.

        Call it after *user* has access to *event*, so the rights come with a membership. Without an
        event only the name applies, because a ticket and staff rights both belong to one.

        Nothing here is ever taken away. A later answer without a flag leaves the rights as they
        are, because administrators also set them by hand and we cannot tell the two apart.
        """
        self._apply_name(user)
        if event is None:
            return
        self._store_ticket(user, event)
        self._grant_rights(user, event)

    def _apply_name(self, user: CustomUser) -> None:
        """Fill a blank display name; a name the user picked on the profile page always wins."""
        if not self.name or user.display_name.strip():
            return
        user.display_name = self.name
        user.save(update_fields=["display_name"])

    def _store_ticket(self, user: CustomUser, event: Event) -> None:
        """
        Record the ticket as proof that *user* holds one for *event*.

        A ticket already recorded for someone else is left alone and logged. That happens when a
        ticket is reassigned to a new email, and only an administrator can tell whether the old
        account should lose it.
        """
        if not self.ticket_id:
            return
        ticket, _created = Ticket.objects.get_or_create(
            event=event,
            ticket_id=self.ticket_id,
            defaults={"user": user},
        )
        if ticket.user_id != user.pk:
            logger.warning(
                "Ticket already recorded for another user",
                event_slug=event.slug,
                user_pk=user.pk,
                other_user_pk=ticket.user_id,
            )

    def _grant_rights(self, user: CustomUser, event: Event) -> None:
        """Give *user* rights at *event* when the ticket says they organize or volunteer."""
        if not (self.volunteers or self.moderates):
            return
        if self.volunteers:
            user.staff_events.add(event)
        if self.moderates:
            user.moderated_events.add(event)
        user.forget_event_rights()
        logger.info("Granted event staff from ticket", event_slug=event.slug, user_pk=user.pk)
