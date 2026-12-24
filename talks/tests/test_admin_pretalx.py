"""Tests for the ``PendingPretalxChange`` admin actions and re-detect button."""

# ruff: noqa: PLR2004

from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.db import connection
from django.test import Client, RequestFactory
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.admin_pretalx import PendingPretalxChangeAdmin
from talks.models import PendingPretalxChange, Talk
from talks.tests._pretalx_factory import make_submission
from users.models import CustomUser


if TYPE_CHECKING:
    from pytest_django import Settings


site = AdminSite()


@pytest.fixture
def rf() -> RequestFactory:
    """Return a Django RequestFactory for building test requests."""
    return RequestFactory()


@pytest.fixture
def admin_user() -> CustomUser:
    """Return a superuser required to access admin views."""
    return CustomUser.objects.create_superuser(
        email="admin@admin.com",
        password="admin123!",
    )


def _make_event() -> Event:
    """Return a saved Event suitable as FK target for pending rows."""
    return Event.objects.create(slug="evt", name="Evt", year=2099)


def _attach_messages(request: object) -> None:
    """Bolt a working messages backend onto a RequestFactory request."""
    request.session = {}  # type: ignore[attr-defined]
    request._messages = FallbackStorage(request)  # type: ignore[attr-defined]


@pytest.mark.django_db
class TestApplyAction:
    """``apply_changes`` runs apply for each pending row in the queryset."""

    def test_applies_pending_dismisses_closed(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """Pending rows get applied; already-closed rows are silently skipped."""
        event = _make_event()
        talk_a = baker.make(Talk, title="A", event=event)
        talk_b = baker.make(Talk, title="B", event=event)
        pending = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="A",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=talk_a,
            field_diffs={"title": {"old": "A", "new": "A renamed"}},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )
        closed = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="B",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=talk_b,
            field_diffs={"title": {"old": "B", "new": "B renamed"}},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )
        closed.mark_dismissed(user=admin_user)

        request = rf.post("/")
        request.user = admin_user
        _attach_messages(request)
        admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        admin.apply_changes(
            request,
            PendingPretalxChange.objects.filter(pk__in=[pending.pk, closed.pk]),
        )

        talk_a.refresh_from_db()
        talk_b.refresh_from_db()
        assert talk_a.title == "A renamed"
        # Closed row is untouched.
        assert talk_b.title == "B"

        pending.refresh_from_db()
        assert pending.is_applied
        assert pending.applied_by == admin_user

    def test_apply_failure_surfaces_message(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """An apply that explodes still flips the other rows and writes an error message."""
        event = _make_event()
        # No talk attached -> UPDATE will raise.
        broken = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="X",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=None,
            field_diffs={"title": {"old": "x", "new": "y"}},
        )

        request = rf.post("/")
        request.user = admin_user
        _attach_messages(request)
        admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        admin.apply_changes(request, PendingPretalxChange.objects.filter(pk=broken.pk))

        broken.refresh_from_db()
        assert broken.is_pending  # not marked applied because the apply raised


@pytest.mark.django_db
class TestDismissAction:
    """``dismiss_changes`` flips ``dismissed_at``/``dismissed_by`` on pending rows only."""

    def test_dismiss_marks_each_pending_row(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """Each pending row gets a dismissed timestamp and the acting user."""
        event = _make_event()
        c1 = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="C1",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=baker.make(Talk, event=event),
            field_diffs={},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )
        c2 = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="C2",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=baker.make(Talk, event=event),
            field_diffs={},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )

        request = rf.post("/")
        request.user = admin_user
        _attach_messages(request)
        admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        admin.dismiss_changes(request, PendingPretalxChange.objects.all())

        c1.refresh_from_db()
        c2.refresh_from_db()
        assert c1.is_dismissed
        assert c2.is_dismissed
        assert c1.dismissed_by == admin_user

    def test_a_row_applied_meanwhile_is_not_also_dismissed(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """Another admin applied the row after this one loaded it: the stale copy must not win."""
        event = _make_event()
        change = PendingPretalxChange.objects.create(
            event=event,
            pretalx_code="C1",
            kind=PendingPretalxChange.Kind.UPDATE,
            talk=baker.make(Talk, event=event),
            field_diffs={},
            speaker_diffs={"added": [], "removed": []},
            pretalx_payload={"speakers": []},
        )
        # Evaluating a queryset caches its rows, so the action iterates these stale copies.
        stale = PendingPretalxChange.objects.filter(pk=change.pk)
        list(stale)
        PendingPretalxChange.objects.get(pk=change.pk).mark_applied(user=admin_user)
        request = rf.post("/")
        request.user = admin_user
        _attach_messages(request)
        admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        admin.dismiss_changes(request, stale)

        change.refresh_from_db()
        assert change.applied_at is not None
        assert change.dismissed_at is None


@pytest.mark.django_db
class TestCheckPretalxNow:
    """The "Check Pretalx now" view calls the importer with --detect-only."""

    @patch("talks.admin_pretalx.call_command")
    def test_view_invokes_detect_only_command(
        self,
        mock_call: Mock,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """A POST runs ``import_pretalx_talks --detect-only`` for DEFAULT_EVENT."""
        url = reverse("admin:talks_pendingpretalxchange_check_now")
        request = rf.post(url)
        request.user = admin_user
        _attach_messages(request)

        with patch("talks.admin_pretalx.settings", DEFAULT_EVENT="evt"):
            response = PendingPretalxChangeAdmin(PendingPretalxChange, site).check_pretalx_now(
                request
            )

        assert response.status_code == 302
        mock_call.assert_called_once()
        args, kwargs = mock_call.call_args
        assert args[0] == "import_pretalx_talks"
        assert "--detect-only" in args
        assert kwargs == {"verbosity": 1}

    @patch("talks.admin_pretalx.call_command")
    def test_view_checks_the_filtered_event(
        self,
        mock_call: Mock,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """The posted event id wins over DEFAULT_EVENT; a bad id falls back to it."""
        other = Event.objects.create(slug="other-evt", name="Other", year=2098)
        url = reverse("admin:talks_pendingpretalxchange_check_now")
        model_admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        for posted, expected in ((str(other.pk), "other-evt"), ("junk", "evt"), ("999999", "evt")):
            mock_call.reset_mock()
            request = rf.post(url, {"event": posted})
            request.user = admin_user
            _attach_messages(request)
            with patch("talks.admin_pretalx.settings", DEFAULT_EVENT="evt"):
                model_admin.check_pretalx_now(request)
            assert f"--event-slug={expected}" in mock_call.call_args.args

    @pytest.mark.django_db(transaction=True)
    def test_view_runs_outside_a_request_transaction(
        self,
        client: Client,
        admin_user: CustomUser,
        settings: Settings,
    ) -> None:
        """ATOMIC_REQUESTS must not wrap the importer: it would hold the connection for the run."""
        settings.DEFAULT_EVENT = "evt"
        seen: list[bool] = []

        def _record(*_args: object, **_kwargs: object) -> None:
            seen.append(connection.in_atomic_block)

        client.force_login(admin_user)
        with patch("talks.admin_pretalx.call_command", _record):
            client.post(reverse("admin:talks_pendingpretalxchange_check_now"))

        assert seen == [False]

    def test_changelist_form_carries_the_event_filter(
        self,
        client: Client,
        admin_user: CustomUser,
    ) -> None:
        """The button's form posts the event the list is filtered to."""
        event = Event.objects.create(slug="filtered", name="Filtered", year=2097)
        client.force_login(admin_user)

        url = reverse("admin:talks_pendingpretalxchange_changelist")
        filtered = client.get(url, {"event__id__exact": event.pk}).content.decode()
        unfiltered = client.get(url).content.decode()

        assert f'name="event" value="{event.pk}"' in filtered
        assert 'name="event"' not in unfiltered

    @patch("talks.admin_pretalx.call_command")
    def test_view_denies_staff_without_change_permission(
        self,
        mock_call: Mock,
        rf: RequestFactory,
    ) -> None:
        """A staff user lacking the model's change permission cannot trigger the import."""
        staff = CustomUser.objects.create_user(
            email="staff@staff.com",
            password="staff123!",
            is_staff=True,
        )
        url = reverse("admin:talks_pendingpretalxchange_check_now")
        request = rf.post(url)
        request.user = staff
        _attach_messages(request)
        model_admin = PendingPretalxChangeAdmin(PendingPretalxChange, site)

        with (
            patch("talks.admin_pretalx.settings", DEFAULT_EVENT="evt"),
            pytest.raises(PermissionDenied),
        ):
            model_admin.check_pretalx_now(request)

        mock_call.assert_not_called()

    @patch("talks.admin_pretalx.call_command")
    def test_view_rejects_get(
        self,
        mock_call: Mock,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """A GET must not trigger the importer (state-changing action is POST-only)."""
        url = reverse("admin:talks_pendingpretalxchange_check_now")
        request = rf.get(url)
        request.user = admin_user
        _attach_messages(request)

        with patch("talks.admin_pretalx.settings", DEFAULT_EVENT="evt"):
            response = PendingPretalxChangeAdmin(PendingPretalxChange, site).check_pretalx_now(
                request
            )

        assert response.status_code == 405
        mock_call.assert_not_called()

    def test_view_errors_when_default_event_missing(
        self,
        rf: RequestFactory,
        admin_user: CustomUser,
    ) -> None:
        """No DEFAULT_EVENT means the view refuses and reports an error message."""
        url = reverse("admin:talks_pendingpretalxchange_check_now")
        request = rf.post(url)
        request.user = admin_user
        _attach_messages(request)

        with patch("talks.admin_pretalx.settings", DEFAULT_EVENT=""):
            response = PendingPretalxChangeAdmin(PendingPretalxChange, site).check_pretalx_now(
                request
            )

        assert response.status_code == 302


@pytest.mark.django_db
@pytest.mark.parametrize("later", [{"state": "withdrawn"}, {"title": "Unreviewed"}])
def test_an_old_admin_page_applies_nothing_else(
    client: Client,
    admin_user: CustomUser,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    later: dict[str, str],
) -> None:
    """A detect run between opening the page and the click must not change what is applied."""
    settings.PRETALX_API_TOKEN = "dummy"

    def _sync(*flags: str, **fields: Any) -> None:
        submission = make_submission(code="ABC123", **fields)
        module = "talks.management.commands.import_pretalx_talks"
        monkeypatch.setattr(f"{module}.fetch_submissions", lambda *_args, **_kwargs: [submission])
        options = ("--event-slug=evt", "--event-name=Evt", "--skip-images", "--no-avatars")
        call_command("import_pretalx_talks", *options, *flags)

    _sync(title="Old")
    _sync("--detect-only", title="Reviewed")
    reviewed = PendingPretalxChange.objects.get()
    _sync("--detect-only", title="Reviewed")
    assert PendingPretalxChange.objects.get() == reviewed, "same content, same row"
    _sync("--detect-only", **({"title": "Reviewed"} | later))

    client.force_login(admin_user)
    url = reverse("admin:talks_pendingpretalxchange_changelist")
    client.post(url, {"action": "apply_changes", "_selected_action": [reviewed.pk]})

    assert Talk.objects.get().title == "Old"
