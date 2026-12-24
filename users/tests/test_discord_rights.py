"""Tests for the rights at an event that come from Discord roles."""

from typing import cast

import pytest
from allauth.socialaccount.models import SocialAccount
from django.utils.functional import SimpleLazyObject

from events.models import DiscordRoleRights, Event
from users.discord_rights import sync_discord_rights
from users.models import CustomUser, DiscordRightGrant, EventAccessGrant, EventRight


pytestmark = pytest.mark.django_db


@pytest.fixture
def event() -> Event:
    """Return a hidden event, where a right is of no use without access."""
    return Event.objects.create(slug="this", name="This", visibility=Event.Visibility.HIDDEN)


@pytest.fixture
def other_event() -> Event:
    """Return a second event, with a table of its own."""
    return Event.objects.create(slug="other", name="Other")


@pytest.fixture
def user() -> CustomUser:
    """Return someone without any right."""
    return CustomUser.objects.create_user(email="discord@example.com")


def _rights(user: CustomUser, event: Event) -> set[str]:
    """Return what *user* may do at *event*, read from the database."""
    fresh = CustomUser.objects.get(pk=user.pk)
    held = {
        EventRight.VOLUNTEER: fresh.staff_event_ids,
        EventRight.MODERATE: fresh.moderated_event_ids,
        EventRight.EDIT_TALKS: fresh.edited_event_ids,
    }
    return {right for right, event_ids in held.items() if event.pk in event_ids}


def test_a_role_gives_the_ticked_rights_and_access(user: CustomUser, event: Event) -> None:
    """Only what is ticked, together with the membership that makes it useful."""
    DiscordRoleRights.objects.create(event=event, role="video", edit_talks=True)

    sync_discord_rights(user, {"video", "attendee"})

    assert _rights(user, event) == {EventRight.EDIT_TALKS}
    assert user.events.filter(pk=event.pk).exists()
    grant = EventAccessGrant.objects.get(user=user, event=event)
    assert grant.source == EventAccessGrant.Source.DISCORD_ROLE


def test_two_roles_add_up(user: CustomUser, event: Event) -> None:
    """Someone with several roles gets the rights of all of them."""
    DiscordRoleRights.objects.create(event=event, role="volunteer", volunteer=True)
    DiscordRoleRights.objects.create(event=event, role="moderator", volunteer=True, moderate=True)

    sync_discord_rights(user, {"volunteer", "moderator"})

    assert _rights(user, event) == {EventRight.VOLUNTEER, EventRight.MODERATE}


def test_events_set_the_same_role_differently(
    user: CustomUser, event: Event, other_event: Event
) -> None:
    """A role can moderate at one conference and only volunteer at the next."""
    DiscordRoleRights.objects.create(event=event, role="volunteer", volunteer=True, moderate=True)
    DiscordRoleRights.objects.create(event=other_event, role="volunteer", volunteer=True)

    sync_discord_rights(user, {"volunteer"})

    assert _rights(user, event) == {EventRight.VOLUNTEER, EventRight.MODERATE}
    assert _rights(user, other_event) == {EventRight.VOLUNTEER}


def test_a_lost_role_takes_its_rights_back(user: CustomUser, event: Event) -> None:
    """The right goes, the access to the event stays."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    sync_discord_rights(user, {"moderator"})

    sync_discord_rights(user, set())

    assert _rights(user, event) == set()
    assert not DiscordRightGrant.objects.exists()
    assert user.events.filter(pk=event.pk).exists()


def test_a_changed_table_applies_at_the_next_login(user: CustomUser, event: Event) -> None:
    """The administrator moves a role from moderating to volunteering."""
    row = DiscordRoleRights.objects.create(event=event, role="volunteer", moderate=True)
    sync_discord_rights(user, {"volunteer"})
    row.moderate, row.volunteer = False, True
    row.save()

    sync_discord_rights(user, {"volunteer"})

    assert _rights(user, event) == {EventRight.VOLUNTEER}


def test_a_right_given_by_hand_survives_losing_the_role(user: CustomUser, event: Event) -> None:
    """It was theirs before Discord had a say, so Discord does not take it."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    user.moderated_events.add(event)

    sync_discord_rights(user, {"moderator"})
    sync_discord_rights(user, set())

    assert _rights(user, event) == {EventRight.MODERATE}


def test_a_right_an_administrator_removed_stays_away(user: CustomUser, event: Event) -> None:
    """Otherwise the next login would undo the administrator's decision."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    sync_discord_rights(user, {"moderator"})
    user.moderated_events.remove(event)

    sync_discord_rights(user, {"moderator"})

    assert _rights(user, event) == set()


def test_a_right_they_had_before_stays_away_once_removed(user: CustomUser, event: Event) -> None:
    """The role offered it all along, so removing it once has to be enough."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    user.moderated_events.add(event)
    sync_discord_rights(user, {"moderator"})
    user.moderated_events.remove(event)

    sync_discord_rights(user, {"moderator"})

    assert _rights(user, event) == set()


def test_removing_the_discord_account_takes_the_rights_back(user: CustomUser, event: Event) -> None:
    """
    No Discord login would ever update them again.

    Rights given by hand stay.
    """
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    user.edited_events.add(event)
    discord = SocialAccount.objects.create(user=user, provider="discord", uid="1")
    second = SocialAccount.objects.create(user=user, provider="discord", uid="2")
    sync_discord_rights(user, {"moderator"})

    second.delete()
    assert _rights(user, event) == {EventRight.MODERATE, EventRight.EDIT_TALKS}

    discord.delete()
    assert _rights(user, event) == {EventRight.EDIT_TALKS}


def test_a_user_with_discord_rights_can_be_deleted(user: CustomUser, event: Event) -> None:
    """Their Discord account goes in the same step, when there is nobody left to update."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    SocialAccount.objects.create(user=user, provider="discord", uid="1")
    sync_discord_rights(user, {"moderator"})

    user.delete()

    assert not DiscordRightGrant.objects.exists()


def test_an_inactive_event_is_left_alone(user: CustomUser, event: Event) -> None:
    """What people could do at a past event stays on record, and nobody new gets in."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    sync_discord_rights(user, {"moderator"})
    Event.objects.filter(pk=event.pk).update(is_active=False)
    newcomer = CustomUser.objects.create_user(email="new@example.com")

    sync_discord_rights(user, set())
    sync_discord_rights(newcomer, {"moderator"})

    assert user.moderated_events.filter(pk=event.pk).exists()
    assert not newcomer.moderated_events.exists()


def test_the_cached_rights_follow(user: CustomUser, event: Event) -> None:
    """The same user object, asked before and after, gives the new answer."""
    DiscordRoleRights.objects.create(event=event, role="moderator", moderate=True)
    assert not user.moderates_any_event

    sync_discord_rights(user, {"moderator"})

    assert user.moderates_any_event


def test_the_lazy_user_of_a_request_is_accepted(user: CustomUser, event: Event) -> None:
    """When a signed-in user connects Discord, the user is ``request.user``, which Django wraps."""
    DiscordRoleRights.objects.create(event=event, role="video", edit_talks=True)
    lazy_user = cast("CustomUser", SimpleLazyObject(lambda: user))

    sync_discord_rights(lazy_user, {"video"})

    assert _rights(user, event) == {EventRight.EDIT_TALKS}
