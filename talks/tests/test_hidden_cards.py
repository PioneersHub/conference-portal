"""Tests for the social cards of talks the public must not see."""

import os
import re
import time
from io import StringIO
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from django.contrib.admin.sites import site
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import RequestFactory
from django.urls import reverse
from model_bakery import baker
from PIL import Image

from events.models import Event
from talks.admin import TalkAdmin
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.images import TalkImageGenerator, is_generated_card_name
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import Talk
from users.models import CustomUser


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from django.test import Client
    from pytest_django import Settings


pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(tmp_path: Path, settings: Settings) -> None:
    """Use an empty media folder."""
    settings.MEDIA_ROOT = tmp_path


def _draw(talk: Talk) -> str:
    """Store a tiny card on *talk* and return its name."""
    ctx = ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None)
    TalkImageGenerator._save_image_to_talk(talk, Image.new("RGB", (8, 8)), "webp", ctx)
    return talk.image.name or ""


def _talk(**fields: Any) -> Talk:
    talk: Talk = baker.make(Talk, image="", title="Embargoed", **fields)
    return talk


def test_a_card_name_cannot_be_guessed(
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    """The ids are counted up, so the name needs a random part, also for the longest slug."""
    talk = _talk(event__slug="s" * 100)
    with django_capture_on_commit_callbacks(execute=True):
        first = _draw(talk)
    with django_capture_on_commit_callbacks(execute=True):
        second = _draw(talk)

    assert re.search(rf"/talk_{talk.pk}_[0-9a-f]{{16}}\.webp$", first)
    assert first != second
    assert is_generated_card_name(second)
    assert not default_storage.exists(first), "the old card is cleaned up"


@pytest.mark.parametrize(
    ("name", "generated"),
    [
        ("talk_1.webp", True),
        ("talk_1_a1b2c3d.webp", True),
        ("talk_1_0123456789abcdef.webp", True),
        ("talk_1_0123456789abcdef_a1b2c3d.jpeg", True),
        ("talk_1_my_own_banner.webp", False),
        ("talk_1_new_photo.webp", False),
        ("talk_2026_keynote_final.jpeg", False),
        ("banner.webp", False),
    ],
)
def test_old_and_new_card_names_are_recognized(name: str, *, generated: bool) -> None:
    """Only a generated card may be deleted, whichever version drew it."""
    assert is_generated_card_name(f"talk_images/evt/{name}") is generated


@pytest.mark.parametrize("hide", [True, False])
def test_hiding_a_talk_in_the_admin_deletes_its_card(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Callable[..., Any],
    *,
    hide: bool,
) -> None:
    """Someone may already know the address of the card."""
    # The change form of a talk has many required parts. The list page saves through the same hook.
    monkeypatch.setattr(TalkAdmin, "list_editable", ["hide"])
    talk = _talk(event__name="Evt", hide=not hide)
    card = _draw(talk)
    client.force_login(CustomUser.objects.create_superuser("root@example.com", "not-used"))

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            reverse("admin:talks_talk_changelist"),
            {
                "form-TOTAL_FORMS": 1,
                "form-INITIAL_FORMS": 1,
                "form-0-id": talk.pk,
                **({"form-0-hide": "on"} if hide else {}),
                "_save": "Save",
            },
        )

    assert response.status_code == 302  # noqa: PLR2004
    talk.refresh_from_db()
    assert talk.hide is hide
    assert bool(talk.image) is not hide
    assert default_storage.exists(card) is not hide


@pytest.mark.parametrize("how", ["one", "selected", "event"])
def test_a_deleted_talk_takes_its_card_along(
    client: Client, django_capture_on_commit_callbacks: Callable[..., Any], how: str
) -> None:
    """The web server would hand out the file forever."""
    talk = _talk(event__name="Evt")
    card = _draw(talk)
    client.force_login(CustomUser.objects.create_superuser("root@example.com", "not-used"))

    with django_capture_on_commit_callbacks(execute=True):
        if how == "event":
            talk.event.delete()
        elif how == "one":
            client.post(reverse("admin:talks_talk_delete", args=[talk.pk]), {"post": "yes"})
        else:
            data = {"action": "delete_selected", "_selected_action": [talk.pk], "post": "yes"}
            client.post(reverse("admin:talks_talk_changelist"), data)

    assert not Talk.objects.filter(pk=talk.pk).exists()
    assert not default_storage.exists(card)


@pytest.mark.parametrize("new_image", ["", "talk_images/evt/banner.webp"])
@pytest.mark.parametrize("uploaded", [True, False])
def test_a_card_goes_when_the_admin_clears_or_replaces_it(
    django_capture_on_commit_callbacks: Callable[..., Any], new_image: str, *, uploaded: bool
) -> None:
    """
    Django keeps the file.

    An image someone uploaded stays, also when hiding the same talk.
    """
    talk = _talk()
    if uploaded:
        talk.image.save("photo.png", ContentFile(b"x"))
    old = talk.image.name if uploaded else _draw(talk)
    talk.image, talk.hide = new_image, True
    request = RequestFactory().post("/")

    with django_capture_on_commit_callbacks(execute=True):
        TalkAdmin(Talk, site).save_model(
            request, talk, Mock(changed_data=["image", "hide"]), change=True
        )

    talk.refresh_from_db()
    assert talk.image == new_image
    assert default_storage.exists(old or "") is uploaded


def test_an_upload_under_the_name_of_a_missing_card_is_kept(
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    """The storage gives the old name away again once that file is gone."""
    talk = _talk()
    card = _draw(talk)
    default_storage.delete(card)
    talk.image = SimpleUploadedFile(card.rpartition("/")[2], b"x")

    with django_capture_on_commit_callbacks(execute=True):
        TalkAdmin(Talk, site).save_model(
            RequestFactory().post("/"), talk, Mock(changed_data=["image"]), change=True
        )

    assert talk.image.name == card
    assert default_storage.exists(card)


class TestClearHiddenCards:
    """``clear_hidden_cards`` deletes the cards of everything out of public view."""

    @staticmethod
    def _run(**options: Any) -> str:
        out = StringIO()
        call_command("clear_hidden_cards", stdout=out, **options)
        return out.getvalue()

    @pytest.mark.parametrize(
        ("fields", "cleared"),
        [
            ({"hide": True}, True),
            ({"event__visibility": Event.Visibility.HIDDEN}, True),
            ({"event__is_active": False}, True),
            ({}, False),
        ],
    )
    def test_only_what_is_not_public(
        self,
        django_capture_on_commit_callbacks: Callable[..., Any],
        fields: dict[str, Any],
        *,
        cleared: bool,
    ) -> None:
        """A public talk keeps its card."""
        public = {"event__visibility": Event.Visibility.PUBLIC, "event__is_active": True}
        talk = _talk(**(public | fields))
        card = _draw(talk)

        self._run(dry_run=True)
        assert default_storage.exists(card)
        with django_capture_on_commit_callbacks(execute=True):
            self._run()

        assert default_storage.exists(card) is not cleared

    def test_an_uploaded_image_is_kept_and_named(self) -> None:
        """Nobody can draw that one again, so a person has to decide."""
        talk = _talk(hide=True, image_locked=True)
        talk.image.save("banner.png", ContentFile(b"x"))

        assert "banner.png" in self._run()
        assert default_storage.exists(talk.image.name or "")

    def test_one_event_only(self) -> None:
        """The other event's card stays."""
        mine, other = _talk(hide=True), _talk(hide=True)
        _draw(mine)
        _draw(other)

        assert "Deleted 1 cards" in self._run(event_slug=mine.event.slug)

        other.refresh_from_db()
        assert other.image

    @pytest.mark.parametrize(
        ("name", "hours", "deleted"),
        [
            ("evt/talk_9.webp", 2, True),
            ("evt/talk_9_0123456789abcdef.webp", 2, True),
            ("talk_9.jpeg", 2, True),
            ("evt/talk_9.webp", 0, False),
            ("evt/banner.webp", 2, False),
        ],
        ids=["old-name", "new-name", "no-event-folder", "import-is-running", "uploaded"],
    )
    def test_a_card_file_that_no_talk_uses(
        self, tmp_path: Path, name: str, hours: int, *, deleted: bool
    ) -> None:
        """Talks that were deleted in the admin used to leave their card behind."""
        shown = _draw(_talk(event__visibility=Event.Visibility.PUBLIC))
        file = tmp_path / "talk_images" / name
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"x")
        long_ago = time.time() - hours * 3600
        for path in (file, tmp_path / shown):
            os.utime(path, (long_ago, long_ago))

        assert f"{int(deleted)} card files" in self._run(dry_run=True)
        assert file.exists()
        self._run()

        assert file.exists() is not deleted
        assert default_storage.exists(shown)

    def test_no_card_was_ever_drawn(self) -> None:
        """The folder does not exist on a new server."""
        assert "0 unused files" in self._run()
        assert "0 unused files" in self._run(event_slug=_talk(event__slug="evt").event.slug)

    def test_a_file_that_goes_meanwhile_does_not_stop_the_command(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An import may replace a card between listing the folder and looking at the file."""
        (tmp_path / "talk_images").mkdir()
        (tmp_path / "talk_images" / "talk_9.webp").write_bytes(b"x")
        monkeypatch.setattr(
            FileSystemStorage, "get_modified_time", Mock(side_effect=FileNotFoundError)
        )

        assert "0 unused files" in self._run()
