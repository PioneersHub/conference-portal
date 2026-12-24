"""Tests for the social cards of talks the public must not see."""

import re
from io import StringIO
from typing import TYPE_CHECKING, Any

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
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
