"""Tests for the administrator's allocation pages: overview, run, preview, apply, and locks."""

from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from events.models import Event
from staffing import allocation, preferences, services
from staffing.duties import Duty
from staffing.models import (
    AllocationRun,
    Assignment,
    Level,
    PlacePreference,
    StaffingSettings,
    StaffRole,
    Wish,
)
from staffing.tests._helpers import rate
from staffing.views_allocation import _why
from users.models import CustomUser
from utils.test_perf import assert_no_n_plus_one


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from django.test.client import Client

    from staffing.tests._helpers import TalkFactory
    from staffing.tests.conftest import Declare
    from talks.models import Room, Talk


def _chair(talk: Talk) -> StaffRole:
    """Return the "Session Chair" role of the talk's event."""
    return StaffRole.objects.get(event_id=talk.event_id, name="Session Chair")


@pytest.fixture(autouse=True)
def _plan_from_yesterday() -> Iterator[None]:
    """Make the allocation treat every test talk as still to come."""
    earlier = timezone.now() - timedelta(days=1)
    with mock.patch("staffing.allocation._now", return_value=earlier):
        yield


def _start(client: Client, event: Event, **data: str) -> AllocationRun:
    """Start a run through the form and return it."""
    response = client.post(f"{reverse('staffing_allocation_run')}?event={event.pk}", data)
    assert response.status_code == HTTPStatus.FOUND
    run = AllocationRun.objects.latest("pk")
    assert response.headers["Location"] == reverse("staffing_allocation_detail", args=[run.pk])
    return run


@pytest.mark.django_db
class TestAccess:
    """The allocation pages are for superusers, and only for events they can see."""

    def test_volunteers_and_attendees_are_refused(
        self,
        client: Client,
        moderator: CustomUser,
        regular_user: CustomUser,
        event: Event,
    ) -> None:
        """Neither an ordinary volunteer nor an attendee can open, start, apply, or lock."""
        run = AllocationRun.objects.create(event=event)
        urls = [
            ("get", reverse("staffing_allocation")),
            ("post", reverse("staffing_allocation_run")),
            ("get", reverse("staffing_allocation_detail", args=[run.pk])),
            ("post", reverse("staffing_allocation_apply", args=[run.pk])),
            ("post", reverse("staffing_allocation_discard", args=[run.pk])),
            ("post", reverse("staffing_lock", args=[1])),
        ]

        for user in (moderator, regular_user):
            client.force_login(user)
            for method, url in urls:
                assert getattr(client, method)(url).status_code == HTTPStatus.FORBIDDEN, url

    def test_tab_is_shown_to_admins_only(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
    ) -> None:
        """The link to the allocation page appears on the grid and the availability page."""
        link = reverse("staffing_allocation").encode()

        for name in ("staffing_grid", "staffing_availability"):
            client.force_login(admin_user)
            assert link in client.get(reverse(name)).content
            client.force_login(moderator)
            assert link not in client.get(reverse(name)).content

    def test_allocation_overview_no_n_plus_one(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
        make_talk: TalkFactory,
    ) -> None:
        """Allocation overview stays O(1) in SQL queries across multiple talks and volunteers."""
        role = StaffRole.objects.get(event=event, name="Session Chair")
        for idx in range(5):
            t = make_talk(offset=idx * 60, title=f"Alloc Talk {idx}")
            vol = baker.make(CustomUser, email=f"alloc-vol-{idx}@example.com")
            vol.staff_events.add(event)
            Assignment.objects.create(talk=t, role=role, user=vol)

        client.force_login(admin_user)
        with assert_no_n_plus_one():
            response = client.get(f"{reverse('staffing_allocation')}?event={event.pk}")
        assert response.status_code == HTTPStatus.OK

    def test_run_of_an_inactive_event_is_404(self, client: Client, admin_user: CustomUser) -> None:
        """A run belongs to its event, and an event taken off the site takes its runs along."""
        hidden = Event.objects.create(slug="gone", name="Gone", is_active=False)
        run = AllocationRun.objects.create(event=hidden)
        client.force_login(admin_user)

        response = client.get(reverse("staffing_allocation_detail", args=[run.pk]))

        assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
class TestOverview:
    """The overview shows coverage, who declared what, and earlier runs."""

    def test_coverage_and_volunteers(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
        timekeeper_role: StaffRole,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """Slots are counted per role, and volunteers who declared come first."""
        first, second = make_talk("One"), make_talk("Two", offset=60)
        put(moderator, first)
        put(moderator, first, timekeeper_role)
        profile = declare(other_moderator, first, second)
        preferences.add_ask(profile, Duty(second), _chair(second))
        profile.note = "Vegetarian"
        profile.save()
        AllocationRun.objects.create(event=event, created_by=admin_user)
        client.force_login(admin_user)

        response = client.get(reverse("staffing_allocation"))

        assert response.status_code == HTTPStatus.OK
        coverage = {
            c.role.name: (c.filled, c.total, c.percent) for c in response.context["coverage"]
        }
        assert coverage == {"Session Chair": (1, 2, 50), "Timekeeper": (1, 2, 50)}
        rows = response.context["volunteers"]
        assert [row.user.email for row in rows] == [
            "mod2@example.com",
            "admin@example.com",
            "mod@example.com",
        ]
        assert (rows[0].free_for, rows[0].wishes, rows[0].minutes) == (2, 1, 0)
        # Two roles in one talk are thirty minutes, not sixty.
        assert rows[2].minutes == 30  # noqa: PLR2004
        assert response.context["declared_count"] == 1
        content = response.content.decode()
        assert "Vegetarian" in content
        assert "nothing declared yet" in content
        assert "Earlier runs" in content

    def test_event_without_talks(
        self, client: Client, admin_user: CustomUser, event: Event
    ) -> None:
        """An empty event shows an empty overview instead of failing."""
        client.force_login(admin_user)

        response = client.get(reverse("staffing_allocation"))

        assert response.context["coverage"] == []
        assert b"no talks or shifts with staff roles" in response.content

    def test_role_without_slots_counts_as_fully_covered(self) -> None:
        """Nothing to fill is not a gap."""
        from staffing.views_allocation import RoleCoverage  # noqa: PLC0415

        assert RoleCoverage(StaffRole(name="Unused")).percent == 100  # noqa: PLR2004


@pytest.mark.django_db
class TestRunPages:
    """A run is started from a form, previewed, and then applied or discarded."""

    def test_start_preview_and_apply(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        event: Event,
        make_talk: TalkFactory,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """The whole path: form, preview with its explanations, apply, and the grid afterwards."""
        wanted, empty, replanned = (make_talk(str(n), offset=n * 60) for n in range(3))
        put(moderator, replanned, source=Assignment.Source.AUTO)
        preferences.add_ask(declare(moderator, wanted), Duty(wanted), _chair(wanted))
        other_profile = declare(other_moderator, replanned)
        preferences.add_ask(other_profile, Duty(wanted), _chair(wanted))
        preferences.add_ask(other_profile, Duty(replanned), _chair(replanned))
        client.force_login(admin_user)

        run = _start(client, event, mode="full", effort="quick")
        preview = client.get(reverse("staffing_allocation_detail", args=[run.pk]))

        assert (run.mode, run.effort, run.created_by) == ("full", 10, admin_user)
        context = preview.context
        assert (context["is_preview"], context["is_stale"], context["is_running"]) == (
            True,
            False,
            False,
        )
        assert (context["added"], context["removed"], context["kept"]) == (2, 1, 0)
        assert [gap.duty.obj for gap in context["gaps"]] == [empty]
        assert context["gaps"][0].reasons == ["Nobody is free here at this time."]
        assert [(lost.user, lost.duty.obj) for lost in context["lost"]] == [
            (other_moderator, wanted)
        ]
        assert "mod@example.com also asked for it" in context["lost"][0].reason
        changes = {
            (group.duty.title, change.kind, change.user.email)
            for group in context["changes"]
            for change in group.changes
        }
        assert changes == {
            ("0", "add", "mod@example.com"),
            ("2", "add", "mod2@example.com"),
            ("2", "remove", "mod@example.com"),
        }
        content = preview.content.decode()
        assert "Preview: nothing is assigned yet" in content
        assert "asked for this" in content
        assert "Apply this plan" in content
        assert "hx-trigger" not in content
        assert Assignment.objects.count() == 1

        applied = client.post(reverse("staffing_allocation_apply", args=[run.pk]), follow=True)

        assert b"The plan is applied." in applied.content
        assert b"Apply this plan" not in applied.content
        assert applied.context["is_preview"] is False
        assert {(a.talk.title, a.user.email) for a in Assignment.objects.all() if a.talk} == {
            ("0", "mod@example.com"),
            ("2", "mod2@example.com"),
        }

    def test_defaults_for_a_malformed_form(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """An unknown mode or effort falls back to the defaults instead of failing."""
        client.force_login(admin_user)

        run = _start(client, event, mode="bogus", effort="bogus")

        assert (run.mode, run.effort) == ("full", 30)

    def test_stale_preview_cannot_be_applied(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        event: Event,
        talk: Talk,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """After a change the page says so and hides the button, and a forced apply is refused."""
        declare(moderator, talk)
        client.force_login(admin_user)
        run = _start(client, event)
        put(other_moderator, talk)

        page = client.get(reverse("staffing_allocation_detail", args=[run.pk]))
        forced = client.post(reverse("staffing_allocation_apply", args=[run.pk]), follow=True)

        assert page.context["is_stale"] is True
        assert b"can no longer be applied" in page.content
        assert b"Apply this plan" not in page.content
        assert b"This plan was not applied." in forced.content
        assert Assignment.objects.get().user == other_moderator

    def test_discard(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
        declare: Declare,
    ) -> None:
        """Discarding returns to the overview and assigns nothing."""
        declare(moderator, talk)
        client.force_login(admin_user)
        run = _start(client, event)

        response = client.post(reverse("staffing_allocation_discard", args=[run.pk]))

        run.refresh_from_db()
        assert response.headers["Location"] == f"{reverse('staffing_allocation')}?event={event.pk}"
        assert run.status == AllocationRun.Status.DISCARDED
        assert not Assignment.objects.exists()

    def test_running_page_polls_until_done(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """
        While a run computes, the page refreshes itself.

        A lost run stops and says so.
        """
        run = AllocationRun.objects.create(event=event, created_by=admin_user)
        client.force_login(admin_user)
        url = reverse("staffing_allocation_detail", args=[run.pk])

        running = client.get(url)
        AllocationRun.objects.filter(pk=run.pk).update(
            created_at=timezone.now() - timedelta(seconds=allocation.RUN_TIMEOUT_SECONDS + 1),
        )
        lost = client.get(url)

        assert running.context["is_running"] is True
        assert b'hx-trigger="every 2s, poll-now"' in running.content
        assert b"data-poll-when-visible" in running.content
        assert b"Computing the plan" in running.content
        assert lost.context["timed_out"] is True
        assert b"hx-trigger" not in lost.content
        assert b"did not finish" in lost.content

    def test_run_from_the_command_line_names_nobody(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """A run of ``allocate_staff`` has no author, so the page does not say "by" anyone."""
        run = AllocationRun.objects.create(event=event, status=AllocationRun.Status.FAILED)
        client.force_login(admin_user)

        response = client.get(reverse("staffing_allocation_detail", args=[run.pk]))

        content = response.content.decode()
        assert "Run of " in content
        assert " by " not in content.split("Run of ", 1)[1].split("</p>", 1)[0]

    def test_failed_run_shows_the_error(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """A failed run shows what went wrong, to pass on."""
        client.force_login(admin_user)
        with mock.patch("staffing.allocation.solver.solve", side_effect=RuntimeError("boom")):
            run = _start(client, event)

        response = client.get(reverse("staffing_allocation_detail", args=[run.pk]))

        assert b"RuntimeError: boom" in response.content

    def test_htmx_poll_returns_204_while_running(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """An HTMX fragment poll while computing returns 204 so no redundant DOM swap occurs."""
        run = AllocationRun.objects.create(
            event=event,
            created_by=admin_user,
            status=AllocationRun.Status.RUNNING,
        )
        client.force_login(admin_user)
        response = client.get(
            reverse("staffing_allocation_detail", args=[run.pk]),
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.NO_CONTENT
        assert response.content == b""

    def test_htmx_poll_returns_run_body_partial_when_finished(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """Once finished, an HTMX fragment poll returns only the run-body partial."""
        run = AllocationRun.objects.create(
            event=event,
            created_by=admin_user,
            status=AllocationRun.Status.FAILED,
            report={"error": "boom"},
        )
        client.force_login(admin_user)
        response = client.get(
            reverse("staffing_allocation_detail", args=[run.pk]),
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == HTTPStatus.OK
        html = response.content.decode()
        assert 'id="run-body"' in html
        assert "<html" not in html.lower()
        assert "hx-select" not in html

    def test_every_reason_is_put_into_words(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        event: Event,
        other_room: Room,
        make_talk: TalkFactory,
        chair_role: StaffRole,
    ) -> None:
        """A stored report with each reason code renders, including for a deleted account."""
        first, second = make_talk("First"), make_talk("Second", room=other_room, offset=35)
        reasons = {"elsewhere": 1, "limit": 2, "tight": 1, "same_talk": 1, "balance": 3, "other": 1}
        lost_cases: list[tuple[str, int | None, list[int], int | None]] = [
            ("full", None, [], chair_role.pk),
            ("elsewhere", second.pk, [], None),
            ("other", None, [999999], None),
            ("other", None, [], None),
        ]
        lost = [
            {
                "user": other_moderator.pk,
                "duty": "talk",
                "id": first.pk,
                "role": role,
                "reason": reason,
                "blocking": {"duty": "talk", "id": blocking} if blocking else None,
                "winners": winners,
            }
            for reason, blocking, winners, role in lost_cases
        ]
        run = AllocationRun.objects.create(
            event=event,
            created_by=admin_user,
            status=AllocationRun.Status.APPLIED,
            solver_status="feasible",
            proposal={
                "add": [
                    {
                        "user": moderator.pk,
                        "duty": "talk",
                        "id": first.pk,
                        "role": chair_role.pk,
                        "score": [["fill", 1000], ["double_up", -300], ["continuity", 25]],
                    },
                    # A talk deleted since the run is skipped, not an error.
                    {
                        "user": moderator.pk,
                        "duty": "talk",
                        "id": 999999,
                        "role": chair_role.pk,
                        "score": [],
                    },
                ],
                "keep": [],
                "remove": [],
            },
            report={
                "open_slots": 3,
                "filled": 1,
                "volunteers": 2,
                "fair_share": 30,
                "loads": {str(moderator.pk): 60, str(other_moderator.pk): 0, "999999": 15},
                "tight": [
                    {
                        "user": moderator.pk,
                        "from": {"duty": "talk", "id": first.pk},
                        "to": {"duty": "talk", "id": second.pk},
                    },
                ],
                "unfilled": [
                    {
                        "duty": "talk",
                        "id": second.pk,
                        "role": chair_role.pk,
                        "missing": 2,
                        "eligible": 9,
                        "reasons": reasons,
                    },
                ],
                "lost": lost,
            },
        )
        client.force_login(admin_user)

        response = client.get(reverse("staffing_allocation_detail", args=[run.pk]))

        assert response.status_code == HTTPStatus.OK
        (gap,) = response.context["gaps"]
        assert gap.reasons == [
            "1 volunteer is on duty elsewhere at that time",
            "2 volunteers have reached their daily limit",
            "1 volunteer would have to change places too quickly",
            "1 volunteer already has another role here",
            "3 volunteers already do a fair share",
            "1 volunteer fits better elsewhere in the plan",
        ]
        assert [item.reason for item in response.context["lost"]] == [
            "The role was already filled by an assignment that stays.",
            "Needed at the same time in: Second (Side Room)",
            "The plan works out better with (deleted user) here.",
            "It did not fit the rest of the plan, for example a daily limit or a change of place.",
        ]
        (group,) = response.context["changes"]
        assert group.changes[0].why == [
            "already here in another role",
            "stays in the same place after a duty they already have",
        ]
        loads = response.context["loads"]
        assert [(load.minutes, load.percent, load.over) for load in loads] == [
            (60, 100, True),
            (15, 25, False),
            (0, 0, False),
        ]
        content = response.content.decode()
        assert "mod@example.com goes from Main Hall to Side Room" in content
        assert "The best plan found in the time given" in content
        assert "asked to be Session Chair in" in content


@pytest.mark.django_db
class TestLocks:
    """An administrator can pin an automatic assignment so that a new run keeps it."""

    def test_toggle_and_effect_on_the_next_run(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        other_moderator: CustomUser,
        event: Event,
        talk: Talk,
        declare: Declare,
        put: Callable[..., Assignment],
    ) -> None:
        """A locked automatic assignment survives a run that would otherwise replace it."""
        assignment = put(moderator, talk, source=Assignment.Source.AUTO)
        preferences.add_ask(declare(other_moderator, talk), Duty(talk), _chair(talk))
        client.force_login(admin_user)
        url = reverse("staffing_lock", args=[assignment.pk])

        grid = client.post(url, HTTP_HX_REQUEST="true")
        locked_run = _start(client, event)

        assert Assignment.objects.get().locked is True
        assert b"staffing-grid-table" in grid.content
        # The button now names the way back, in the agenda as visible text.
        assert b'<span class="">Unlock</span>' in grid.content
        assert locked_run.proposal["remove"] == []

        client.post(url)
        unlocked_run = _start(client, event)

        assert Assignment.objects.get().locked is False
        assert [item["user"] for item in unlocked_run.proposal["remove"]] == [moderator.pk]

    def test_only_automatic_assignments_have_a_lock(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """A manual assignment is always kept, so there is nothing to lock, and no button for it."""
        claimed = put(moderator, talk)
        client.force_login(admin_user)

        response = client.post(reverse("staffing_lock", args=[claimed.pk]))
        grid = client.get(reverse("staffing_grid"))

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert reverse("staffing_lock", args=[claimed.pk]).encode() not in grid.content


@pytest.mark.django_db
def test_event_room_change_time_drives_the_grid_warning(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    event: Event,
    other_room: Room,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """An event with a long walk between rooms warns about a gap that is fine elsewhere."""
    put(moderator, make_talk("Earlier", room=other_room))
    later = make_talk("Later", offset=45)
    StaffingSettings.objects.create(event=event, transition_minutes=20)
    client.force_login(admin_user)

    response = client.post(
        reverse("staffing_assign", args=["talk", later.pk, chair_role.pk, 0]),
        {"user_id": moderator.pk},
        HTTP_HX_REQUEST="true",
    )

    assert "20 minutes or less to change places" in response.context["staffing_warning"]


@pytest.mark.django_db
def test_admin_pages_for_runs_and_settings(
    client: Client, admin_user: CustomUser, event: Event
) -> None:
    """The run list is read-only, and an event's staffing settings are edited on the event."""
    AllocationRun.objects.create(event=event, created_by=admin_user)
    baker.make(CustomUser, email="x@example.com")
    client.force_login(admin_user)

    runs = client.get(reverse("admin:staffing_allocationrun_changelist"))
    add = client.get(reverse("admin:staffing_allocationrun_add"))
    event_page = client.get(reverse("admin:events_event_change", args=[event.pk]))

    assert runs.status_code == HTTPStatus.OK
    assert add.status_code == HTTPStatus.FORBIDDEN
    assert b"staffing_settings-TOTAL_FORMS" in event_page.content


@pytest.mark.django_db
class TestHardening:
    """Changes that came out of the security review of these pages."""

    def test_second_click_leads_to_the_run_in_progress(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """While a plan is being computed, the form starts no second search for the event."""
        running = AllocationRun.objects.create(event=event, created_by=admin_user)
        client.force_login(admin_user)

        response = client.post(
            f"{reverse('staffing_allocation_run')}?event={event.pk}",
            {"mode": "full"},
            follow=True,
        )

        assert AllocationRun.objects.count() == 1
        assert response.redirect_chain[0][0] == reverse(
            "staffing_allocation_detail",
            args=[running.pk],
        )
        assert b"already being computed" in response.content

    def test_a_lost_run_does_not_block_a_new_one(
        self,
        client: Client,
        admin_user: CustomUser,
        event: Event,
    ) -> None:
        """A run that never finished stops counting as in progress after the timeout."""
        lost = AllocationRun.objects.create(event=event, created_by=admin_user)
        AllocationRun.objects.filter(pk=lost.pk).update(
            created_at=timezone.now() - timedelta(seconds=allocation.RUN_TIMEOUT_SECONDS + 1),
        )
        client.force_login(admin_user)

        run = _start(client, event)

        assert run.pk != lost.pk

    def test_every_change_takes_the_event_lock(
        self,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
        chair_role: StaffRole,
        declare: Declare,
    ) -> None:
        """Assigning, clearing, and applying all serialize on the event, so none interleave."""
        from staffing import services  # noqa: PLC0415

        declare(moderator, talk)
        run = allocation.start_run(event, admin_user, AllocationRun.Mode.FULL, 5)

        with mock.patch("staffing.services.lock_staffing") as lock:
            services.assign(admin_user, Duty(talk), chair_role, 0, moderator)
            with pytest.raises(allocation.RunNotApplicableError):
                # Stale by now, because of the assignment. The lock is taken before the check.
                allocation.apply_run(run, admin_user)

        assert lock.call_args_list == [mock.call(event.pk)] * 2

    def test_toggling_a_lock_takes_the_event_lock(
        self,
        client: Client,
        admin_user: CustomUser,
        moderator: CustomUser,
        event: Event,
        talk: Talk,
        put: Callable[..., Assignment],
    ) -> None:
        """A lock set while a plan is applied must not slip in after the plan's staleness check."""
        assignment = put(moderator, talk, source=Assignment.Source.AUTO)
        client.force_login(admin_user)

        with mock.patch("staffing.services.lock_staffing") as lock:
            client.post(reverse("staffing_lock", args=[assignment.pk]))

        assert lock.call_args_list == [mock.call(event.pk)]
        assert Assignment.objects.get().locked is True


@pytest.mark.django_db
def test_needs_attention_lists_flags_and_mismatches(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    other_moderator: CustomUser,
    event: Event,
    room: Room,
    make_talk: TalkFactory,
    chair_role: StaffRole,
    timekeeper_role: StaffRole,
    declare: Declare,
    put: Callable[..., Assignment],
) -> None:
    """Each kind of problem is listed with its reason; a duty that matches is not listed."""
    flagged, silent, no_longer, watched, fine = (
        make_talk(title, offset=24 * 60 + n * 60)
        for n, title in enumerate(("Flagged", "Silent", "No longer", "Watched", "Fine"))
    )
    third = baker.make(CustomUser, email="mod3@example.com")
    third.events.add(event)
    third.staff_events.add(event)
    services.give_up(moderator, put(moderator, flagged), "Ill")
    services.give_up(moderator, put(moderator, silent), "")
    c = put(moderator, no_longer, timekeeper_role)
    Assignment.objects.filter(pk=c.pk).update(flag="availability")
    profile = declare(other_moderator, watched, fine)
    preferences.set_wish(profile, Duty(watched), Wish.Kind.ATTEND)
    put(other_moderator, watched)
    put(other_moderator, fine)
    never = declare(third, fine)
    preferences.set_place_level(never, "room", room.pk, Level.NEVER)
    put(third, fine, timekeeper_role)
    client.force_login(admin_user)

    response = client.get(reverse("staffing_allocation"))

    reasons = [(item.duty.title, item.reason) for item in response.context["attention"]]
    assert reasons == [
        ("Flagged", "Gave up the spot: Ill"),
        ("Silent", "Gave up the spot: no reason given"),
        ("No longer", "No longer free at this time."),
        ("Watched", "Plans to be in an audience at this time."),
        ("Fine", "Ruled out this place."),
    ]
    assert b"Needs your attention" in response.content


@pytest.mark.django_db
def test_a_coming_duty_of_a_deactivated_account_needs_attention(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
    put: Callable[..., Assignment],
) -> None:
    """That person cannot log in to see the duty; one that is over is history and not listed."""
    put(moderator, make_talk("Coming", offset=24 * 60))
    put(moderator, make_talk("Over", offset=-24 * 60))
    moderator.is_active = False
    moderator.save(update_fields=["is_active"])
    client.force_login(admin_user)

    response = client.get(reverse("staffing_allocation"))

    reasons = [(item.duty.title, item.reason) for item in response.context["attention"]]
    assert reasons == [("Coming", "The account is deactivated.")]


@pytest.mark.django_db
def test_a_role_ruled_out_needs_attention(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    chair_role: StaffRole,
    declare: Declare,
    put: Callable[..., Assignment],
) -> None:
    """A volunteer who said "never" to the role they hold is listed; nothing else is."""
    profile = declare(moderator, talk)
    preferences.set_role_level(profile, chair_role, Level.NEVER)
    put(moderator, talk)
    client.force_login(admin_user)

    response = client.get(reverse("staffing_allocation"))

    assert [item.reason for item in response.context["attention"]] == ["Ruled out this role."]


@pytest.mark.django_db
def test_a_duty_ruled_out_needs_attention(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    declare: Declare,
    put: Callable[..., Assignment],
) -> None:
    """A "Never" on the talk itself is named as such, not as the room."""
    profile = declare(moderator, talk)
    rate(profile, Duty(talk), Level.NEVER)
    put(moderator, talk)
    client.force_login(admin_user)

    response = client.get(reverse("staffing_allocation"))

    assert [item.reason for item in response.context["attention"]] == ["Ruled out this duty."]


@pytest.mark.django_db
def test_an_ask_for_one_role_is_no_answer_for_another(
    client: Client,
    admin_user: CustomUser,
    moderator: CustomUser,
    talk: Talk,
    timekeeper_role: StaffRole,
    put: Callable[..., Assignment],
) -> None:
    """Asked to chair in a room they ruled out, then given the timekeeping: that needs a look."""
    profile = preferences.get_or_create_profile(moderator, talk.event)
    PlacePreference.objects.create(profile=profile, room=talk.room, level=Level.NEVER)
    preferences.add_ask(profile, Duty(talk), _chair(talk))
    put(moderator, talk, timekeeper_role)
    client.force_login(admin_user)

    response = client.get(reverse("staffing_allocation"))

    assert [item.reason for item in response.context["attention"]] == ["Ruled out this place."]


def test_a_granted_ask_names_its_choice() -> None:
    """The preview says which of the volunteer's asks at that time they got."""
    assert _why([["request", 340], ["fill", 1000]], 2) == ["asked for this, #2 on their list"]
    assert _why([["request", 400]]) == ["asked for this"]


@pytest.mark.django_db
def test_a_coming_duty_of_a_former_volunteer_needs_attention(
    client: Client,
    event: Event,
    admin_user: CustomUser,
    moderator: CustomUser,
    make_talk: TalkFactory,
) -> None:
    """They get no reminder and do not see the duty, so the slot only looks staffed."""
    talk = make_talk("Coming", offset=24 * 60)
    Assignment.objects.create(talk=talk, role=_chair(talk), user=moderator)
    moderator.staff_events.remove(event)
    client.force_login(admin_user)

    found = client.get(reverse("staffing_allocation")).context["attention"]

    assert [item.reason for item in found] == ["No longer a volunteer for this event."]


@pytest.mark.django_db
def test_a_plan_of_another_event_is_in_the_way(
    client: Client, moderator: CustomUser, event: Event, talk: Talk
) -> None:
    """One search keeps several processor cores busy, so only one runs at a time."""
    secret = Event.objects.create(
        slug="secret", name="Secret", year=2099, visibility=Event.Visibility.HIDDEN
    )
    AllocationRun.objects.create(event=secret)
    moderator.managed_events.add(event)
    client.force_login(moderator)

    page = client.post(f"{reverse('staffing_allocation_run')}?event={event.pk}", follow=True)

    assert not AllocationRun.objects.filter(event=event).exists()
    assert "another event" in page.content.decode()
    assert "Secret" not in page.content.decode()
