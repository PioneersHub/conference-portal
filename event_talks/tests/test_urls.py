"""Tests for project-level URL configuration."""

from http import HTTPStatus
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from django.conf import settings
from django.urls import reverse

from users.models import CustomUser


if TYPE_CHECKING:
    from pathlib import Path

    from django.test import Client
    from pytest_django import Settings
    from pytest_mock import MockerFixture


def test_admin_mounted_at_configured_url() -> None:
    """The admin is mounted at settings.ADMIN_URL, not a hardcoded '/admin/'."""
    assert reverse("admin:index") == "/" + settings.ADMIN_URL


@pytest.fixture
def healthy_host(mocker: MockerFixture) -> None:
    """
    Pin the psutil-backed Disk and Memory probes to healthy readings.

    Both warn past 90 % usage, and one warning is enough to make the endpoint answer 500, so leaving
    them live would turn a test into a test of whichever machine runs it.
    """
    mocker.patch("psutil.disk_usage", return_value=SimpleNamespace(percent=42.0))
    mocker.patch(
        "psutil.virtual_memory",
        return_value=SimpleNamespace(available=8 * 1024**3, total=16 * 1024**3, percent=50.0),
    )


@pytest.mark.django_db
@pytest.mark.usefixtures("healthy_host")
def test_health_endpoint_excludes_mail_check(client: Client) -> None:
    """
    The public liveness probe must not run the Mail check.

    The Mail check opens a real SMTP/Mailgun connection on every hit; on this unauthenticated,
    constantly-probed endpoint that is both an outbound-connection amplifier and a source of false
    "unhealthy" status (and deploy rollbacks) during ESP outages.
    """
    response = client.get("/ht/?format=json")

    assert response.status_code == HTTPStatus.OK
    body = response.content.decode()
    assert "Mail" not in body
    # Guard the assertion above against a refactor that empties the check list: "Mail" would then
    # be absent for the wrong reason.
    assert "Database" in body


@pytest.mark.django_db
@pytest.mark.usefixtures("healthy_host")
def test_public_health_endpoint_writes_nothing_to_storage(
    client: Client, settings: Settings, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Anyone can hit /ht/, so it must not save a test file on each request."""
    settings.MEDIA_ROOT = tmp_path
    save = mocker.patch("django.core.files.storage.FileSystemStorage.save")

    response = client.get("/ht/?format=json")

    assert response.status_code == HTTPStatus.OK
    assert "Storage" not in response.content.decode()
    save.assert_not_called()
    assert not any(tmp_path.iterdir())


@pytest.mark.django_db
@pytest.mark.usefixtures("healthy_host")
def test_storage_health_is_checked_for_staff_only(
    client: Client, admin_user: CustomUser, settings: Settings, tmp_path: Path
) -> None:
    """
    /ht/storage/ adds the Storage check for staff, and is a 404 for anyone else.

    A redirect to the admin login would give away the admin path that DJANGO_ADMIN_URL hides.
    """
    settings.MEDIA_ROOT = tmp_path
    attendee = CustomUser.objects.create_user(email="attendee@example.com")

    anonymous = client.get("/ht/storage/?format=json")
    client.force_login(attendee)
    not_staff = client.get("/ht/storage/?format=json")
    client.force_login(admin_user)
    staff = client.get("/ht/storage/?format=json")

    assert anonymous.status_code == HTTPStatus.NOT_FOUND
    assert not_staff.status_code == HTTPStatus.NOT_FOUND
    assert settings.ADMIN_URL not in not_staff.get("Location", "")
    assert staff.status_code == HTTPStatus.OK
    assert "Storage" in staff.content.decode()


@pytest.mark.django_db
@pytest.mark.usefixtures("healthy_host")
@pytest.mark.parametrize("accept", ["garbage", "text/plain", "*/*"])
def test_public_health_page_is_brief(client: Client, accept: str) -> None:
    """Any Accept header gets the check names and states, without paths or host names."""
    response = client.get("/ht/", headers={"accept": accept})
    assert response.status_code == HTTPStatus.OK
    assert response.json() == dict.fromkeys(("Cache", "Database", "Disk", "Memory"), "OK")


@pytest.mark.django_db
def test_public_health_page_fails_without_details(client: Client, mocker: MockerFixture) -> None:
    """A failing check still answers 500, which the container probe relies on."""
    mocker.patch("psutil.disk_usage", side_effect=OSError("/secret/path"))
    response = client.get("/ht/")
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.json()["Disk"] == "failed"
    assert "secret" not in response.content.decode()
