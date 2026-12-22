"""Tests for the project-wide middleware."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.http import HttpRequest, HttpResponse, HttpResponseBase, HttpResponseRedirect
from django.test import RequestFactory
from django.urls import reverse

from event_talks.middleware import HtmxLoginMiddleware, VaryOnHtmxMiddleware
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


@pytest.mark.django_db
def test_a_poll_after_the_session_ended_sends_the_page_to_the_login(client: Client) -> None:
    """The login page used to appear inside the fragment that was polling."""
    fragment = reverse("staffing_grid")
    page = "http://testserver/talks/saved/?q=x"

    response = client.get(fragment, headers={"HX-Request": "true", "HX-Current-URL": page})

    assert response.status_code == HTTPStatus.OK
    assert "Location" not in response
    assert response["HX-Redirect"] == f"{reverse('account_login')}?next=/talks/saved/%3Fq%3Dx"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "headers",
    [
        {"HX-Request": "true", "HX-Request-Type": "full", "HX-Current-URL": "http://testserver/"},
        {"HX-Request": "true"},
        # Not ours, so not a place to return to.
        {"HX-Request": "true", "HX-Current-URL": "https://evil.example.com/x"},
    ],
    ids=["full-page", "no-current-page", "other-site"],
)
def test_otherwise_the_login_returns_to_what_was_asked_for(
    client: Client, headers: dict[str, str]
) -> None:
    """Following a link through HTMX is a normal page load."""
    asked = reverse("staffing_grid")
    response = client.get(asked, headers=headers)
    assert response["HX-Redirect"] == f"{reverse('account_login')}?next={asked}"


@pytest.mark.django_db
def test_a_normal_request_is_redirected_as_before(client: Client) -> None:
    """Without HTMX the browser follows the redirect itself."""
    response = client.get(reverse("staffing_grid"))
    assert response.status_code == HTTPStatus.FOUND


def _through_htmx_login(answer: HttpResponse) -> HttpResponse:
    request = RequestFactory().get(
        "/somewhere/", headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/page/"}
    )
    return HtmxLoginMiddleware(lambda _request: answer)(request)


def test_the_login_redirect_keeps_cookies_and_headers() -> None:
    """Logging out through HTMX has to delete the session cookie and show its message."""
    answer = HttpResponseRedirect(reverse("account_login"))
    answer.set_cookie("messages", "Your account has been deleted.")
    answer["X-Frame-Options"] = "DENY"

    response = _through_htmx_login(answer)

    assert response["HX-Redirect"] == reverse("account_login")
    assert response.cookies["messages"].value == "Your account has been deleted."
    assert response["X-Frame-Options"] == "DENY"


def test_the_reason_on_a_login_redirect_is_kept() -> None:
    """The login page explains a deactivated account from this parameter."""
    target = f"{reverse('account_login')}?error=inactive"
    assert _through_htmx_login(HttpResponseRedirect(target))["HX-Redirect"] == target


def test_a_redirect_to_another_site_is_left_alone() -> None:
    """Its login may well have the same path."""
    target = f"https://other.example.com{reverse('account_login')}"
    assert _through_htmx_login(HttpResponseRedirect(target))["Location"] == target
