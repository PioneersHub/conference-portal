"""Tests for ``users.merge.move_owned_rows``, which keeps an orphan's data through a merge."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import Model
from django.utils import timezone
from model_bakery import baker

from events.models import DiscordRoleRights, Event
from staffing.models import (
    AllocationRun,
    Assignment,
    GivenUp,
    Shift,
    StaffRole,
    Station,
    VolunteerProfile,
)
from talks.models import Room, Talk
from talks.models_pretalx import PendingPretalxChange
from talks.models_qa import Answer, Question, QuestionVote
from talks.models_rating import Rating, SavedTalk
from users.discord_rights import sync_discord_rights
from users.merge import _OWNED_ROWS, HANDLED_ELSEWHERE, absorb_account, move_owned_rows
from users.models import CustomUser, Ticket


if TYPE_CHECKING:
    from pytest_mock import MockerFixture


pytestmark = pytest.mark.django_db


@pytest.fixture
def event() -> Event:
    """Return an event for the rows to belong to."""
    return Event.objects.create(slug="merge", name="Merge", year=2099)


@pytest.fixture
def talk(event: Event) -> Talk:
    """Return a talk in *event*."""
    room = baker.make(Room, name="Hall", event=event)
    return baker.make(Talk, title="Talk", room=room, event=event)


@pytest.fixture
def chair_role(event: Event) -> StaffRole:
    """Return the session chair role every new event gets."""
    return StaffRole.objects.get(event=event, name="Session Chair")


@pytest.fixture
def orphan() -> CustomUser:
    """Return the Discord-only account that is merged away."""
    return CustomUser.objects.create_user(email="orphan@example.com")


@pytest.fixture
def target() -> CustomUser:
    """Return the account that keeps the data."""
    return CustomUser.objects.create_user(email="target@example.com")


def test_moves_every_owned_row(
    event: Event,
    talk: Talk,
    chair_role: StaffRole,
    orphan: CustomUser,
    target: CustomUser,
) -> None:
    """Each row type the orphan owns ends up on the target instead of cascading away."""
    question = baker.make(Question, talk=talk, user=orphan)
    rows = [
        baker.make(Ticket, user=orphan, event=event, ticket_id="T-1"),
        baker.make(SavedTalk, user=orphan, talk=talk),
        baker.make(Rating, user=orphan, talk=talk, score=4),
        question,
        baker.make(QuestionVote, user=orphan, question=question),
        baker.make(Answer, user=orphan, question=question),
        baker.make(Assignment, user=orphan, talk=talk, role=chair_role),
        baker.make(GivenUp, user=orphan, talk=talk, role=chair_role),
        baker.make(VolunteerProfile, user=orphan, event=event),
    ]
    talk.session_chair = orphan
    talk.save(update_fields=["session_chair"])

    move_owned_rows(orphan, target)

    for row in rows:
        row.refresh_from_db()
        assert row.user_id == target.pk, type(row).__name__  # type: ignore[attr-defined]
    talk.refresh_from_db()
    assert talk.session_chair_id == target.pk


@dataclass(frozen=True)
class _Scene:
    """The objects a row needs, so one parametrized test can build every model."""

    event: Event
    talk: Talk
    question: Question
    role: StaffRole


#: Builds one row for *user*. *n* separates the two rows where a non-key field must differ.
type _RowMaker = Callable[[CustomUser, _Scene, int], Model]

_CLASHING_ROWS: dict[str, _RowMaker] = {
    "rating": lambda user, s, n: baker.make(Rating, user=user, talk=s.talk, score=3 + n),
    "saved_talk": lambda user, s, _: baker.make(SavedTalk, user=user, talk=s.talk),
    "vote": lambda user, s, _: baker.make(QuestionVote, user=user, question=s.question),
    "assignment": lambda user, s, n: baker.make(
        Assignment, user=user, talk=s.talk, role=s.role, slot_index=n
    ),
    "volunteer_profile": lambda user, s, _: baker.make(VolunteerProfile, user=user, event=s.event),
}


@pytest.mark.parametrize("make_row", _CLASHING_ROWS.values(), ids=_CLASHING_ROWS.keys())
def test_keeps_the_targets_row_when_both_hold_the_same_key(
    make_row: _RowMaker,
    event: Event,
    talk: Talk,
    chair_role: StaffRole,
    orphan: CustomUser,
    target: CustomUser,
) -> None:
    """A row that would break a unique key stays on the orphan, and the target's own row wins."""
    scene = _Scene(
        event=event, talk=talk, question=baker.make(Question, talk=talk), role=chair_role
    )
    kept = make_row(target, scene, 0)
    duplicate = make_row(orphan, scene, 1)

    move_owned_rows(orphan, target)

    kept.refresh_from_db()
    duplicate.refresh_from_db()
    assert kept.user_id == target.pk  # type: ignore[attr-defined]
    assert duplicate.user_id == orphan.pk  # type: ignore[attr-defined]


@pytest.mark.parametrize(("kept", "dropped"), [(False, True), (True, False)])
def test_a_talk_both_accounts_saved_stays_marked_as_going(
    orphan: CustomUser,
    target: CustomUser,
    talk: Talk,
    kept: bool,  # noqa: FBT001
    dropped: bool,  # noqa: FBT001
) -> None:
    """Only one of the two rows survives, and the "I'm going" mark of either must not get lost."""
    SavedTalk.objects.create(user=target, talk=talk, going=kept)
    SavedTalk.objects.create(user=orphan, talk=talk, going=dropped)

    move_owned_rows(orphan, target)

    assert SavedTalk.objects.get(user=target, talk=talk).going


def test_a_talk_assignment_does_not_block_a_shift_assignment(
    event: Event,
    talk: Talk,
    chair_role: StaffRole,
    orphan: CustomUser,
    target: CustomUser,
) -> None:
    """The talk key and the shift key each match only their own kind of assignment."""
    shift_role = StaffRole.objects.create(event=event, name="Badge", scope=StaffRole.Scope.SHIFTS)
    station = Station.objects.create(event=event, name="Reception")
    start = timezone.now() + timedelta(days=1)
    shift = Shift.objects.create(station=station, start=start, end=start + timedelta(hours=2))
    baker.make(Assignment, user=target, talk=talk, role=chair_role)
    moved = baker.make(Assignment, user=orphan, shift=shift, role=shift_role)

    move_owned_rows(orphan, target)

    moved.refresh_from_db()
    assert moved.user_id == target.pk


def test_keeps_the_orphans_staff_history(
    event: Event, orphan: CustomUser, target: CustomUser
) -> None:
    """Import reviews and admin log entries by a Discord staff account survive the merge."""
    applied = baker.make(PendingPretalxChange, event=event, applied_by=orphan)
    dismissed = baker.make(PendingPretalxChange, event=event, dismissed_by=orphan)
    entry = LogEntry.objects.create(
        user=orphan,
        content_type=ContentType.objects.get_for_model(Event),
        object_id=str(event.pk),
        object_repr=str(event),
        action_flag=ADDITION,
    )

    move_owned_rows(orphan, target)

    applied.refresh_from_db()
    dismissed.refresh_from_db()
    entry.refresh_from_db()
    assert applied.applied_by_id == target.pk
    assert dismissed.dismissed_by_id == target.pk
    assert entry.user_id == target.pk


def test_every_relation_to_the_user_is_handled() -> None:
    """
    A new foreign key or many-to-many to the user must be added to the merge on purpose.

    Walks the forward side, so a key declared with related_name="+" (hidden from the user's reverse
    accessors) is caught too. That is how the staffing ``created_by`` fields were missed.
    """
    owned = {(model._meta.label, field) for model, field, _keys in _OWNED_ROWS}
    relations = {
        (model._meta.label, field.name)
        for model in apps.get_models()
        for field in model._meta.get_fields()
        if getattr(field, "concrete", False)
        and field.is_relation
        and not field.auto_created
        and field.related_model is CustomUser
    }
    relations |= {("users.CustomUser", f.name) for f in CustomUser._meta.many_to_many}

    assert relations - owned - HANDLED_ELSEWHERE == set()


def test_staffing_records_keep_their_author(
    event: Event, orphan: CustomUser, target: CustomUser
) -> None:
    """Who created an allocation run survives the merge instead of turning into nobody."""
    run = baker.make(AllocationRun, event=event, created_by=orphan)

    move_owned_rows(orphan, target)
    orphan.delete()

    run.refresh_from_db()
    assert run.created_by == target


def test_verified_emails_move_as_secondary_addresses(
    orphan: CustomUser, target: CustomUser
) -> None:
    """The orphan's verified address keeps working for the person; others are dropped."""
    # create_user already made each account's primary address; mark both verified.
    EmailAddress.objects.filter(user__in=[orphan, target]).update(verified=True)
    # Already the target's, in another case: it stays the target's one row, not a second copy.
    EmailAddress.objects.create(user=orphan, email="Target@Example.com", verified=True)
    EmailAddress.objects.create(user=orphan, email="unproven@example.com", verified=False)

    move_owned_rows(orphan, target)
    orphan.delete()

    kept = dict(EmailAddress.objects.filter(user=target).values_list("email", "primary"))
    assert kept == {"target@example.com": True, "orphan@example.com": False}


@pytest.mark.parametrize("proven", ["shared@example.com", "Shared@Example.com"])
def test_a_verified_address_verifies_the_targets_unproven_copy(
    orphan: CustomUser, target: CustomUser, proven: str
) -> None:
    """
    The orphan proved an address the target only holds unverified: the target's copy is verified.

    Skipping it as already held, as the merge did, dropped the only proof the person had. Logging in
    by email code with that address then stopped working. In the same case, the database refuses to
    have both copies verified at once.
    """
    EmailAddress.objects.create(user=target, email="shared@example.com", verified=False)
    EmailAddress.objects.create(user=orphan, email=proven, verified=True)

    move_owned_rows(orphan, target)
    orphan.delete()

    shared = EmailAddress.objects.filter(user=target, email__iexact="shared@example.com")
    assert list(shared.values_list("email", "verified")) == [("shared@example.com", True)]


def test_groups_and_permissions_carry_over(orphan: CustomUser, target: CustomUser) -> None:
    """Rights granted to the orphan by hand are not lost with it."""
    group = Group.objects.create(name="Moderators")
    permission = Permission.objects.get(codename="view_talk")
    orphan.groups.add(group)
    orphan.user_permissions.add(permission)

    move_owned_rows(orphan, target)

    assert list(target.groups.all()) == [group]
    assert list(target.user_permissions.all()) == [permission]


def test_takes_the_staffing_locks_of_both_accounts_events_in_order(
    event: Event,
    talk: Talk,
    chair_role: StaffRole,
    orphan: CustomUser,
    target: CustomUser,
    mocker: MockerFixture,
) -> None:
    """Event locks first, in id order, then the two users, as every staffing writer does."""
    other = Event.objects.create(slug="merge-other", name="Other", year=2099)
    other_talk = baker.make(Talk, event=other, room=baker.make(Room, event=other))
    baker.make(Assignment, user=orphan, talk=other_talk, role=StaffRole.objects.get(event=other))
    baker.make(Assignment, user=target, talk=talk, role=chair_role)
    calls = mocker.Mock()
    mocker.patch("users.merge.services.lock_staffing", calls.event)
    mocker.patch("users.merge.services.lock_users", calls.users)

    move_owned_rows(orphan, target)

    assert calls.mock_calls == [
        mocker.call.event(min(event.pk, other.pk)),
        mocker.call.event(max(event.pk, other.pk)),
        mocker.call.users((orphan.pk, target.pk)),
    ]


def test_names_fill_only_the_blanks(orphan: CustomUser, target: CustomUser) -> None:
    """What the kept account says about itself wins; the rest would be lost with the orphan."""
    orphan.first_name, orphan.display_name, orphan.preferred_language = "Ada", "Countess", "de"
    target.display_name = "Lady A"
    target.save()

    absorb_account(orphan, target)

    target.refresh_from_db()
    assert (target.first_name, target.display_name, target.preferred_language) == (
        "Ada",
        "Lady A",
        "de",
    )


def test_creating_an_account_for_a_taken_address_leaves_nothing(target: CustomUser) -> None:
    """The account and its address are written together or not at all."""
    EmailAddress.objects.create(user=target, email="second@example.com", verified=True)

    with pytest.raises(IntegrityError), transaction.atomic():
        CustomUser.objects.create_user(email="second@example.com")
    assert not CustomUser.objects.filter(email="second@example.com").exists()


def test_rights_move_and_still_follow_the_discord_role() -> None:
    """A right from the orphan's Discord role goes with the role; one the target had stays."""
    event = Event.objects.create(slug="rights", name="Rights", year=2026)
    DiscordRoleRights.objects.create(event=event, role="lead", moderate=True, edit_talks=True)
    target = CustomUser.objects.create_user(email="kept@example.com")
    target.moderated_events.add(event)
    orphan = CustomUser.objects.create_user(email="gone@example.com")
    sync_discord_rights(orphan, {"lead"})

    absorb_account(orphan, target)
    assert list(target.edited_events.all()) == [event]
    sync_discord_rights(target, set())

    assert list(target.moderated_events.all()) == [event]
    assert not target.edited_events.exists()
