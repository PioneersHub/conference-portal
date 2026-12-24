"""Tests for the data migration that gives every event its own speaker profiles."""

from importlib import import_module
from typing import TYPE_CHECKING

import pytest
from django.apps import apps
from django.core.files.base import ContentFile
from model_bakery import baker

from events.models import Event
from talks.models import Person, Speaker, Talk


if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django import Settings
    from pytest_mock import MockerFixture


migration = import_module("talks.migrations.0054_split_speakers_by_event")

pytestmark = pytest.mark.django_db


def _event(slug: str, year: int, visibility: str = Event.Visibility.PUBLIC) -> Event:
    return Event.objects.create(slug=slug, name=slug, year=year, visibility=visibility)


def _speaker(code: str, *events: Event) -> Speaker:
    """Create a speaker as before the split: one row, with a talk at each of *events*."""
    speaker = baker.make(
        Speaker, name="Ada", biography="Bio", pretalx_id=code, avatar="https://x/a"
    )
    for event in events:
        baker.make(Talk, event=event, title=f"{code} at {event.slug}").speakers.add(speaker)
    return speaker


def test_each_event_gets_a_profile_and_they_stay_linked(settings: Settings, tmp_path: Path) -> None:
    """The address of the speaker keeps showing all talks, and each photo is a file of its own."""
    settings.MEDIA_ROOT = tmp_path
    old, new = _event("old", 2025), _event("new", 2026)
    ada = _speaker("ADA", old, new)
    ada.photo.save("ada.webp", ContentFile(b"photo"), save=False)
    ada.photo_source = ada.avatar
    ada.save()

    migration.forwards(apps, None)

    ada.refresh_from_db()
    copy = Speaker.objects.get(event=old)
    assert (ada.event, copy.pretalx_id, copy.biography) == (new, "ADA", "Bio")
    assert ada.person is not None
    assert ada.person == copy.person
    assert [talk.event for talk in ada.talks.all()] == [new]
    assert [talk.event for talk in copy.talks.all()] == [old]
    assert copy.has_current_photo
    assert copy.photo.name != ada.photo.name
    assert copy.photo.read() == b"photo"


def test_most_speakers_only_learn_their_event(settings: Settings, tmp_path: Path) -> None:
    """One event needs no copy and no link, and a speaker without a talk has no event."""
    settings.MEDIA_ROOT = tmp_path
    event = _event("only", 2026)
    ada, bob = _speaker("ADA", event), _speaker("BOB")

    migration.forwards(apps, None)

    ada.refresh_from_db()
    bob.refresh_from_db()
    assert (ada.event, bob.event, Speaker.objects.count()) == (event, None, 2)
    assert not Person.objects.exists()


def test_the_public_address_does_not_move_to_a_hidden_event(
    settings: Settings, tmp_path: Path
) -> None:
    """The row keeps its address, so it must stay with an event that visitors can see."""
    settings.MEDIA_ROOT = tmp_path
    public = _event("now", 2026)
    hidden = _event("next", 2027, Event.Visibility.HIDDEN)
    linked = _speaker("ADA", public, hidden)
    linked.person = Person.objects.create()
    linked.photo_source, linked.photo = linked.avatar, "speaker_photos/lost.webp"
    linked.save()

    migration.forwards(apps, None)

    linked.refresh_from_db()
    copy = Speaker.objects.get(event=hidden)
    assert (linked.event, copy.person) == (public, linked.person)
    # The file is gone, so the copy says that it has none, and the next sync downloads it.
    assert (copy.photo.name, copy.photo_source) == ("", "")


def test_the_address_stays_where_a_talk_is_visible(settings: Settings, tmp_path: Path) -> None:
    """A newer event with nothing but a hidden talk would turn the public page into a 404."""
    settings.MEDIA_ROOT = tmp_path
    old, new = _event("old", 2025), _event("new", 2026)
    ada = _speaker("ADA", old, new)
    Talk.objects.filter(event=new).update(hide=True)

    migration.forwards(apps, None)

    ada.refresh_from_db()
    assert ada.event == old


def test_a_failure_leaves_no_copied_photo(
    settings: Settings, tmp_path: Path, mocker: MockerFixture
) -> None:
    """The database goes back on its own, but files do not."""
    settings.MEDIA_ROOT = tmp_path
    ada = _speaker("ADA", _event("old", 2025), _event("new", 2026))
    ada.photo.save("ada.webp", ContentFile(b"photo"))
    before = [path for path in tmp_path.rglob("*") if path.is_file()]
    copy_photo = mocker.spy(migration, "_copy_photo")
    mocker.patch.object(Speaker, "save", side_effect=[None, OSError("disk full")])

    with pytest.raises(OSError, match="disk full"):
        migration.forwards(apps, None)

    assert copy_photo.call_count == 1
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == before
