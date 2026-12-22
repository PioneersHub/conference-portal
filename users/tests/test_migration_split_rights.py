"""Tests for the data migration that splits event staff into volunteers and moderators."""

from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.auth.models import Group
from model_bakery import baker

from events.models import Event
from users.models import CustomUser


migration = import_module("users.migrations.0016_split_staff_rights")


@pytest.mark.django_db
def test_staff_keep_moderating_and_lose_the_empty_admin() -> None:
    """Nobody loses a right they used; staff status stays only where it opens something."""
    event = Event.objects.create(slug="mine", name="Mine")
    volunteer = baker.make(CustomUser, email="v@example.com", is_staff=True)
    volunteer.staff_events.add(event)
    already = baker.make(CustomUser, email="m@example.com")
    already.staff_events.add(event)
    already.moderated_events.add(event)
    attendee = baker.make(CustomUser, email="a@example.com")
    attendee.events.add(event)
    admin = baker.make(CustomUser, email="s@example.com", is_staff=True, is_superuser=True)
    in_a_group = baker.make(CustomUser, email="g@example.com", is_staff=True)
    in_a_group.groups.add(Group.objects.create(name="Program"))

    migration.forwards(apps, None)

    assert set(CustomUser.objects.filter(moderated_events=event)) == {volunteer, already}
    assert list(volunteer.staff_events.all()) == [event]
    assert set(CustomUser.objects.filter(is_staff=True)) == {admin, in_a_group}
