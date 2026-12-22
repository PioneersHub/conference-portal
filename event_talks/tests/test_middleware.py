"""Tests for the project-wide middleware."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.http import HttpRequest, HttpResponse, HttpResponseBase
from django.urls import reverse

from event_talks.middleware import VaryOnHtmxMiddleware
from users.models import CustomUser


if TYPE_CHECKING:
    from django.test import Client


def _vary(response: HttpResponseBase) -> list[str]:
    return [part.strip() for part in response.get("Vary", "").split(",")]


@pytest.mark.django_db
@pytest.mark.parametrize("headers", [{}, {"HX-Request": "true"}], ids=["page", "fragment"])
def test_talk_list_varies_on_the_htmx_headers(client: Client, headers: dict[str, str]) -> None:
    """
    The full page and the fragment of the talk list both name the HTMX headers in ``Vary``.

    The view answers one URL with either, so a browser cache keyed on the URL alone could show the
    fragment where the page belongs.
    """
    response = client.get(reverse("talk_list"), headers=headers)

    assert {"HX-Request", "HX-Request-Type"} <= set(_vary(response))


def test_existing_vary_header_is_kept() -> None:
    """The middleware adds to a view's own ``Vary`` header instead of replacing it."""

    def view(_request: HttpRequest) -> HttpResponse:
        response = HttpResponse()
        response["Vary"] = "Cookie"
        return response

    response = VaryOnHtmxMiddleware(view)(HttpRequest())

    assert _vary(response) == ["Cookie", "HX-Request", "HX-Request-Type"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path",
    ["/talks/?q=%00", "/talks/?track=a%00b", "/talks/speakers/?q=%00", "/talks/%00/", "/?%00=1"],
)
def test_a_nul_in_the_url_is_a_bad_request(client: Client, path: str) -> None:
    """PostgreSQL refuses text with a NUL, so each of these was a 500 in production."""
    client.force_login(CustomUser.objects.create_user(email="ada@example.com"))
    assert client.get(path).status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.django_db
def test_a_nul_in_a_form_is_a_bad_request(client: Client) -> None:
    """The login form looks the posted event up by its slug."""
    response = client.post(reverse("account_login"), {"email": "a@example.com", "event": "x\0"})
    assert response.status_code == HTTPStatus.BAD_REQUEST
