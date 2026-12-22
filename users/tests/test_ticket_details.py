"""
Tests that a validated ticket's details land on the account: name, ticket id, and staff rights.

The validation API answers with the ticket holder's name, the ticket id, and whether they organize
or volunteer. Without these, an account created by the login flow has no name and shows up as a
masked email, has no ``Ticket`` record, and needs an administrator to make its owner event staff.
"""

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from django.core import mail
from django.urls import reverse

from events.models import Event
from users.adapters import AccountAdapter
from users.models import MAX_DISPLAY_NAME_LENGTH, MAX_TICKET_ID_LENGTH, CustomUser, Ticket
from users.ticket_details import VALIDATION_API_INCLUDE, TicketDetails


if TYPE_CHECKING:
    import respx
    from pytest_django import Settings


API_URL = "https://fake-api.example.com/validate"
EMAIL = "julio@example.com"


@pytest.fixture
def ticket_api(settings: Settings, httpx2_mock: respx.Router) -> respx.Router:
    """Point the fallback validation API at a mock, with no whitelist and no OAuth."""
    settings.AUTHORIZED_EMAILS_WHITELIST = []
    settings.EMAIL_VALIDATION_API_URL_FALLBACK = API_URL
    settings.EMAIL_VALIDATION_API_TIMEOUT = 1
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_ID = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_CLIENT_SECRET = ""
    settings.EMAIL_VALIDATION_API_OAUTH2_TOKEN_URL = ""
    return httpx2_mock


@pytest.fixture
def event() -> Event:
    """Return an active ticketed event with a validation API of its own."""
    return Event.objects.create(
        name="Ticketed", slug="ticketed", year=2026, is_active=True, validation_api_url=API_URL
    )


@pytest.mark.django_db
class TestFallbackApi:
    """The fallback API answers for every event without an API, so it cannot speak for one."""

    @pytest.fixture
    def fallback_event(self) -> Event:
        """Return an active ticketed event that relies on the fallback validation API."""
        return Event.objects.create(name="Other", slug="other", year=2026, is_active=True)

    def test_staff_flags_are_ignored(self, ticket_api: respx.Router, fallback_event: Event) -> None:
        """A volunteer flag from the fallback does not make anyone staff of this event."""
        _answer(
            ticket_api,
            name="Julio Batista Silva",
            ticket_id="P37N9-1",
            is_organizer=True,
            is_volunteer=True,
        )
        user = _authorize_existing(fallback_event)

        assert user.team_event_ids == frozenset()
        assert user.events.filter(pk=fallback_event.pk).exists()
        assert user.display_name == "Julio Batista Silva"
        assert list(user.tickets.values_list("ticket_id", flat=True)) == ["P37N9-1"]


def _answer(router: respx.Router, **payload: Any) -> None:
    """Make the mocked validation API reply with ``valid=True`` plus *payload*."""
    router.post(API_URL).respond(200, json={"valid": True, **payload})


def _authorize_existing(event: Event, user: CustomUser | None = None) -> CustomUser:
    """
    Run the account through the adapter for *event*, and return it reloaded.

    Creates the account unless one is given. The check itself writes nothing, so this then applies
    what it earned, as a completed login does.
    """
    user = user or CustomUser.objects.create_user(email=EMAIL)
    adapter = AccountAdapter()
    adapter.set_selected_event(event)
    assert adapter.is_email_authorized(EMAIL) is True
    adapter.pending_access().apply(user)
    user.refresh_from_db()
    return user


def _log_in_new(client: Any, event: Event) -> CustomUser:
    """
    Log in through the real forms, which creates the account, and return it.

    Requesting the code must leave the account bare: anyone can type any address. The details land
    only once the code from the email is entered.
    """
    client.post(reverse("account_request_login_code"), {"email": EMAIL, "event": event.slug})
    user = CustomUser.objects.get(email=EMAIL)
    assert not user.events.exists()
    assert user.display_name == ""
    assert not user.emailaddress_set.filter(verified=True).exists()

    code = re.search(r"login code is: (\S+)", str(mail.outbox[-1].body))
    assert code, mail.outbox[-1].body
    client.post(reverse("account_confirm_login_code"), {"code": code.group(1)})
    user.refresh_from_db()
    assert user.emailaddress_set.filter(email=EMAIL, verified=True).exists()
    return user


class TestFromValidation:
    """Parsing the API answer keeps what is usable and drops the rest."""

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("Julio Batista Silva", "Julio Batista Silva"),
            ("  Julio   Batista\tSilva ", "Julio Batista Silva"),
            (None, ""),
            (42, ""),
            ("", ""),
            ("!!", ""),
            ("A\u200bB", ""),
            ("x" * (MAX_DISPLAY_NAME_LENGTH + 1), ""),
            ("x" * MAX_DISPLAY_NAME_LENGTH, "x" * MAX_DISPLAY_NAME_LENGTH),
        ],
    )
    def test_name(self, name: object, expected: str) -> None:
        """Tidy the whitespace and drop anything the profile form would reject."""
        assert TicketDetails.from_validation({"valid": True, "name": name}).name == expected

    @pytest.mark.parametrize(
        ("ticket_id", "expected"),
        [
            (" ABC23-1 ", "ABC23-1"),
            ("x" * MAX_TICKET_ID_LENGTH, "x" * MAX_TICKET_ID_LENGTH),
            ("x" * (MAX_TICKET_ID_LENGTH + 1), ""),
            (123, ""),
            (None, ""),
        ],
    )
    def test_ticket_id(self, ticket_id: object, expected: str) -> None:
        """Keep a ticket id only if it fits the Ticket model."""
        assert TicketDetails.from_validation({"ticket_id": ticket_id}).ticket_id == expected

    @pytest.mark.parametrize(
        ("flags", "rights"),
        [
            ({"is_organizer": True}, (True, True)),
            ({"is_volunteer": True}, (True, False)),
            ({"is_organizer": False, "is_volunteer": False}, (False, False)),
            ({"is_speaker": True, "is_sponsor": True}, (False, False)),
            ({"is_organizer": "true"}, (False, False)),
            ({"is_volunteer": 1}, (False, False)),
            ({}, (False, False)),
        ],
    )
    def test_rights(self, flags: dict[str, object], rights: tuple[bool, bool]) -> None:
        """
        Both flags make a volunteer, and only the organizer one a moderator as well.

        Only a literal true counts; nothing truthy-looking does.
        """
        details = TicketDetails.from_validation({"valid": True, **flags})

        assert (details.volunteers, details.moderates) == rights

    def test_no_answer(self) -> None:
        """No answer at all parses to nothing to apply."""
        assert TicketDetails.from_validation(None) == TicketDetails()


@pytest.mark.django_db
class TestExistingUser:
    """An account that exists but is not yet linked to the event goes through the API."""

    def test_request_asks_for_the_details(self, ticket_api: respx.Router, event: Event) -> None:
        """The API returns the details only when asked for them."""
        _answer(ticket_api)
        _authorize_existing(event)

        sent = json.loads(ticket_api.calls[0].request.content)
        assert sent == {"email": EMAIL, "include": VALIDATION_API_INCLUDE}

    def test_details_land_on_the_account(self, ticket_api: respx.Router, event: Event) -> None:
        """Name, ticket and staff rights all arrive once the ticket validates."""
        _answer(ticket_api, name="Julio Batista Silva", ticket_id="P37N9-1", is_organizer=True)
        user = _authorize_existing(event)

        assert user.moderated_event_ids == {event.pk}

        assert user.display_name == "Julio Batista Silva"
        assert list(user.tickets.values_list("event", "ticket_id")) == [(event.pk, "P37N9-1")]
        assert user.staff_event_ids == {event.pk}
        assert user.events.filter(pk=event.pk).exists()

    def test_chosen_display_name_is_kept(self, ticket_api: respx.Router, event: Event) -> None:
        """A name the user picked on the profile page is never overwritten."""
        _answer(ticket_api, name="Julio Batista Silva")
        user = CustomUser.objects.create_user(email=EMAIL)
        CustomUser.objects.filter(email=EMAIL).update(display_name="jbs")
        user.refresh_from_db()

        assert _authorize_existing(event, user).display_name == "jbs"

    def test_plain_attendee_gets_no_staff_rights(
        self,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """A speaker or sponsor ticket is not an organizer or volunteer one."""
        _answer(ticket_api, is_speaker=True, is_organizer=False, is_volunteer=False)
        user = _authorize_existing(event)

        assert user.staff_event_ids == frozenset()

    def test_failed_validation_applies_nothing(
        self,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """A rejected ticket carries nothing worth trusting, even if the body has it."""
        ticket_api.post(API_URL).respond(
            200,
            json={"valid": False, "name": "Someone Else", "ticket_id": "X-1", "is_organizer": True},
        )
        user = CustomUser.objects.create_user(email=EMAIL)
        adapter = AccountAdapter()
        adapter.set_selected_event(event)

        assert adapter.is_email_authorized(EMAIL) is False

        user.refresh_from_db()
        assert user.display_name == ""
        assert not Ticket.objects.exists()
        assert user.staff_event_ids == frozenset()

    def test_ticket_of_another_user_is_left_alone(
        self,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """A reassigned ticket stays with its first holder until an administrator moves it."""
        other = CustomUser.objects.create_user(email="other@example.com")
        Ticket.objects.create(user=other, event=event, ticket_id="P37N9-1")
        _answer(ticket_api, ticket_id="P37N9-1")

        user = _authorize_existing(event)

        assert Ticket.objects.get(event=event, ticket_id="P37N9-1").user == other
        assert not user.tickets.exists()

    def test_same_ticket_again_is_not_duplicated(
        self,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """Validating the same ticket twice keeps one record."""
        _answer(ticket_api, ticket_id="P37N9-1")
        user = CustomUser.objects.create_user(email=EMAIL)
        Ticket.objects.create(user=user, event=event, ticket_id="P37N9-1")

        _authorize_existing(event, user)

        assert Ticket.objects.filter(event=event).count() == 1

    def test_staff_rights_are_never_taken_away(
        self,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """An administrator's grant survives an answer that carries no staff flag."""
        _answer(ticket_api, is_organizer=False, is_volunteer=False)
        user = CustomUser.objects.create_user(email=EMAIL)
        user.staff_events.add(event)

        assert _authorize_existing(event, user).staff_event_ids == {event.pk}


@pytest.mark.django_db
class TestNewUser:
    """The login view creates the account, then takes the details the adapter kept."""

    def test_new_account_gets_the_details(
        self,
        client: Any,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """End to end through the login form: name, ticket and staff rights on the new account."""
        _answer(ticket_api, name="Julio Batista Silva", ticket_id="P37N9-1", is_volunteer=True)

        user = _log_in_new(client, event)

        assert user.moderated_event_ids == frozenset()
        assert user.display_name == "Julio Batista Silva"
        assert list(user.tickets.values_list("ticket_id", flat=True)) == ["P37N9-1"]
        assert user.staff_event_ids == {event.pk}
        assert user.events.filter(pk=event.pk).exists()

    def test_old_api_answer_changes_nothing(
        self,
        client: Any,
        ticket_api: respx.Router,
        event: Event,
    ) -> None:
        """An API that ignores ``include`` leaves the account as it was before this feature."""
        _answer(ticket_api)

        user = _log_in_new(client, event)

        assert user.display_name == ""
        assert not user.tickets.exists()
        assert user.staff_event_ids == frozenset()


def test_apply_without_validation_is_a_no_op() -> None:
    """With no validated ticket there is nothing to apply, and nothing is saved."""
    user = CustomUser(email=EMAIL)
    # Would fail on any save or relation access: this test has no database.
    AccountAdapter().pending_access().ticket.apply(user, None)
    assert user.display_name == ""


@pytest.mark.django_db
def test_without_event_only_the_name_applies() -> None:
    """A ticket and staff rights belong to an event; with none, only the name is copied."""
    user = CustomUser.objects.create_user(email=EMAIL)
    TicketDetails(name="Julio", ticket_id="P37N9-1", moderates=True).apply(user, None)

    user.refresh_from_db()
    assert user.display_name == "Julio"
    assert not Ticket.objects.exists()
    assert user.staff_event_ids == frozenset()
