"""Tests for people who edit the talks of single events on the admin site."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from model_bakery import baker

from events.models import Event
from talks.models import Rating, Speaker, Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from django.forms import BaseForm
    from django.test import Client


pytestmark = pytest.mark.django_db

VIDEO_LINK = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.fixture
def event() -> Event:
    """Return the hidden event whose talks the editor edits."""
    return Event.objects.create(slug="mine", name="Mine", visibility=Event.Visibility.HIDDEN)


@pytest.fixture
def other_event() -> Event:
    """Return an event where the editor is only an attendee."""
    return Event.objects.create(slug="other", name="Elsewhere", visibility=Event.Visibility.PUBLIC)


@pytest.fixture
def talk(event: Event) -> Talk:
    """Return a talk the editor may edit."""
    talk = baker.make(Talk, event=event, title="My talk", video_link="")
    talk.speakers.add(baker.make(Speaker, name="Ada Mine"))
    return talk


@pytest.fixture
def other_talk(other_event: Event) -> Talk:
    """Return a talk the editor may only read."""
    talk = baker.make(Talk, event=other_event, title="Their talk", video_link="")
    talk.speakers.add(baker.make(Speaker, name="Bob Elsewhere"))
    return talk


@pytest.fixture
def editor(client: Client, event: Event, other_event: Event) -> CustomUser:
    """Return a signed-in talk editor of one event, without staff status."""
    user = CustomUser.objects.create_user(email="video@example.com")
    user.events.add(event, other_event)
    user.edited_events.add(event)
    client.force_login(user)
    return user


def _change_url(talk: Talk) -> str:
    return reverse("admin:talks_talk_change", args=[talk.pk])


def _form_data(form: BaseForm) -> dict[str, object]:
    """Return what a browser would send when *form* is saved unchanged."""
    data: dict[str, object] = {}
    for name in form.fields:
        value = form[name].value()
        widget = form.fields[name].widget
        if hasattr(widget, "decompress"):
            parts = widget.decompress(value)
            data.update({f"{name}_{i}": part or "" for i, part in enumerate(parts)})
        elif isinstance(value, bool):
            data |= {name: "on"} if value else {}
        elif value:
            data[name] = value
    return data


@pytest.mark.usefixtures("editor")
class TestTheirEvent:
    """What the right opens."""

    def test_the_list_holds_their_talks_only(
        self, client: Client, talk: Talk, other_talk: Talk
    ) -> None:
        """Neither the talks nor the filter options of another event show."""
        page = client.get(reverse("admin:talks_talk_changelist"))

        assert page.status_code == HTTPStatus.OK
        assert list(page.context["cl"].result_list) == [talk]
        assert other_talk.title not in page.content.decode()
        assert other_talk.event.name not in page.content.decode()

    def test_changes_the_video_link(self, client: Client, talk: Talk) -> None:
        """The reason the video team needs this right."""
        form = client.get(_change_url(talk)).context["adminform"].form
        data = _form_data(form) | {"video_link": VIDEO_LINK}

        response = client.post(_change_url(talk), data)

        assert response.status_code == HTTPStatus.FOUND, response.context["errors"]
        talk.refresh_from_db()
        # Saving adds a player option to the link, so compare the video only.
        assert talk.video_link.startswith(VIDEO_LINK)

    def test_cannot_move_the_talk_to_another_event(
        self, client: Client, talk: Talk, other_event: Event
    ) -> None:
        """A forged event is ignored, so a talk cannot land where they have no say."""
        form = client.get(_change_url(talk)).context["adminform"].form
        assert "event" not in form.fields
        before = talk.event_id

        client.post(_change_url(talk), _form_data(form) | {"event": other_event.pk})

        talk.refresh_from_db()
        assert talk.event_id == before

    @pytest.mark.usefixtures("other_talk")
    def test_offers_the_speakers_of_their_event(self, client: Client, talk: Talk) -> None:
        """Speakers of other events, maybe hidden ones, are not theirs to see."""
        form = client.get(_change_url(talk)).context["adminform"].form

        offered = form.fields["speakers"].queryset
        assert [speaker.name for speaker in offered] == ["Ada Mine"]

    def test_ratings_stay_with_the_moderators(self, client: Client, talk: Talk) -> None:
        """The list does not show what the talk page hides from them."""
        baker.make(Rating, talk=talk, score=2)

        columns = client.get(reverse("admin:talks_talk_changelist")).context["cl"].list_display

        assert not {"avg_rating", "num_ratings"} & set(columns)

    @pytest.mark.parametrize("lookup", ["_average_rating__gte", "_rating_count"])
    def test_ratings_cannot_be_guessed_from_a_filter(
        self, client: Client, talk: Talk, lookup: str
    ) -> None:
        """A filter typed into the address would tell which talks have a good average."""
        baker.make(Rating, talk=talk, score=2)

        response = client.get(reverse("admin:talks_talk_changelist"), {lookup: "1"})

        # Django answers a filter it does not know by going back to the plain list.
        assert response.status_code == HTTPStatus.FOUND

    def test_the_history_is_closed(self, client: Client, talk: Talk) -> None:
        """It shows the email address of everyone who changed the talk."""
        history = reverse("admin:talks_talk_history", args=[talk.pk])

        assert client.get(history).status_code == HTTPStatus.FORBIDDEN
        assert history not in client.get(_change_url(talk)).content.decode()

    def test_cannot_change_the_pretalx_link(self, client: Client, talk: Talk) -> None:
        """A code borrowed from another event's talk would take over that talk's short link."""
        form = client.get(_change_url(talk)).context["adminform"].form

        assert "pretalx_link" not in form.fields

    def test_the_talk_page_links_to_the_form(
        self, client: Client, talk: Talk, other_talk: Talk
    ) -> None:
        """They have no other way to learn the address of the admin site."""
        mine = client.get(reverse("talk_detail", args=[talk.pk]))
        theirs = client.get(reverse("talk_detail", args=[other_talk.pk]))

        assert _change_url(talk) in mine.content.decode()
        assert _change_url(other_talk) not in theirs.content.decode()


@pytest.mark.usefixtures("editor")
class TestEverythingElse:
    """What stays closed."""

    def test_another_event_is_refused(self, client: Client, other_talk: Talk) -> None:
        """Knowing the id of a talk does not help."""
        response = client.post(_change_url(other_talk), {"video_link": VIDEO_LINK})

        other_talk.refresh_from_db()
        assert other_talk.video_link == ""
        # Django sends people back to the front page for an object they cannot see.
        assert response.status_code == HTTPStatus.FOUND

    def test_no_adding_and_no_deleting(self, client: Client, talk: Talk) -> None:
        """Talks come from Pretalx, and leave with an administrator."""
        delete_url = reverse("admin:talks_talk_delete", args=[talk.pk])

        assert client.get(reverse("admin:talks_talk_add")).status_code == HTTPStatus.FORBIDDEN
        assert client.post(delete_url, {"post": "yes"}).status_code == HTTPStatus.FORBIDDEN
        client.post(
            reverse("admin:talks_talk_changelist"),
            {"action": "delete_selected", "_selected_action": [talk.pk], "post": "yes"},
        )
        assert Talk.objects.filter(pk=talk.pk).exists()

    @pytest.mark.parametrize(
        "name",
        [
            "users_customuser_changelist",
            "users_customuser_select",
            "users_customuser_add_staffuser",
            "events_event_changelist",
            "talks_speaker_changelist",
            "talks_rating_changelist",
            "talks_question_changelist",
            "talks_pendingpretalxchange_changelist",
            "staffing_assignment_changelist",
        ],
    )
    def test_other_pages_are_closed(self, client: Client, name: str) -> None:
        """The way into the admin site opens the talks and nothing more."""
        response = client.get(reverse(f"admin:{name}"), follow=True)

        assert response.status_code == HTTPStatus.FORBIDDEN

    def test_the_front_page_lists_only_talks(self, client: Client) -> None:
        """No section shows that they could not open."""
        apps = client.get(reverse("admin:index")).context["app_list"]

        assert [model["object_name"] for app in apps for model in app["models"]] == ["Talk"]


class TestWhoGetsIn:
    """The door to the admin site."""

    @pytest.mark.parametrize("relation", ["events", "staff_events", "moderated_events"])
    def test_other_rights_do_not_open_it(
        self, client: Client, event: Event, talk: Talk, relation: str
    ) -> None:
        """Volunteers and moderators work on the normal site."""
        user = CustomUser.objects.create_user(email="other@example.com")
        getattr(user, relation).add(event)
        client.force_login(user)

        assert client.get(_change_url(talk)).status_code == HTTPStatus.FOUND
        assert (
            _change_url(talk)
            not in client.get(reverse("talk_detail", args=[talk.pk])).content.decode()
        )

    @pytest.mark.usefixtures("editor")
    def test_an_event_that_is_over_closes_it(self, client: Client, event: Event) -> None:
        """The right counts for active events, like the other two."""
        Event.objects.filter(pk=event.pk).update(is_active=False)

        assert client.get(reverse("admin:index")).status_code == HTTPStatus.FOUND

    def test_staff_with_the_permission_keep_every_event(
        self, client: Client, talk: Talk, other_talk: Talk
    ) -> None:
        """Django's own permission counts for all events, also for someone who edits one."""
        user = CustomUser.objects.create_user(email="staff@example.com", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="change_talk"))
        user.edited_events.add(talk.event)
        client.force_login(user)

        page = client.get(reverse("admin:talks_talk_changelist"))

        assert set(page.context["cl"].result_list) == {talk, other_talk}
        assert (
            _change_url(other_talk)
            in client.get(reverse("talk_detail", args=[other_talk.pk])).content.decode()
        )


def test_seeing_all_talks_does_not_widen_the_editing(
    client: Client, talk: Talk, other_talk: Talk
) -> None:
    """Someone who may view every talk by Django's permission still edits only their event."""
    user = CustomUser.objects.create_user(email="viewer@example.com", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="view_talk"))
    user.edited_events.add(talk.event)
    client.force_login(user)

    form = client.get(_change_url(talk)).context["adminform"].form
    history = reverse("admin:talks_talk_history", args=[talk.pk])

    assert "event" not in form.fields
    assert [speaker.name for speaker in form.fields["speakers"].queryset] == ["Ada Mine"]
    assert client.post(_change_url(other_talk)).status_code == HTTPStatus.FORBIDDEN
    assert client.get(history).status_code == HTTPStatus.OK


@pytest.mark.parametrize("relation", ["staff_events", "moderated_events", "edited_events"])
def test_every_right_opens_a_hidden_event(event: Event, talk: Talk, relation: str) -> None:
    """Someone with a right but no ticket still has to reach the talks."""
    user = CustomUser.objects.create_user(email="no-ticket@example.com")
    getattr(user, relation).add(event)

    assert list(Talk.objects.accessible_to(user)) == [talk]
    assert list(user.visible_events()) == [event]
