"""Project-wide middleware that does not belong to one app."""

from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import BadRequest
from django.shortcuts import resolve_url
from django.utils.cache import patch_cache_control, patch_vary_headers
from django_htmx.middleware import HtmxDetails


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, HttpResponse


class VaryOnHtmxMiddleware:
    """
    Mark every response as depending on the ``HX-Request`` and ``HX-Request-Type`` headers.

    Many views answer the same URL with a full page or with a fragment, depending on these headers
    (see ``talks.utils.wants_htmx_fragment``), and the talk and Q&A lists push those URLs into the
    browser history. Without ``Vary`` the browser may cache the fragment under the page URL and
    later show it alone, for example on a back navigation. Setting it here covers every view,
    including ones written later, instead of relying on each view to remember it.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the next callable in the middleware chain."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """
        Add HTMX headers to ``Vary`` and mark authenticated HTML responses ``private, no-store``.

        Marking authenticated HTML responses ``private, no-store`` prevents the Service Worker (and
        shared proxies) from storing personalized pages containing private notes, superuser
        comments, or hidden-event talks.
        """
        response = self.get_response(request)
        patch_vary_headers(response, ("HX-Request", "HX-Request-Type"))
        user = getattr(request, "user", None)
        if (
            getattr(user, "is_authenticated", False)
            and response.get("Content-Type", "").startswith("text/html")
            and not response.has_header("Cache-Control")
        ):
            patch_cache_control(response, private=True, no_store=True)
        return response


class HtmxLoginMiddleware:
    """
    Send the whole page to the login when an HTMX request turns out to need one.

    When a session ends, the next poll of an open page is redirected to the login. The browser
    follows that on its own, so HTMX received the login page and put it into the small fragment it
    was refreshing. ``HX-Redirect`` makes HTMX load the login page itself.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the next callable in the middleware chain."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Turn a redirect to the login into one that HTMX applies to the page."""
        response = self.get_response(request)
        login_url = resolve_url(settings.LOGIN_URL)
        target = response.get("Location", "")
        parts = urlsplit(target)
        if (
            request.headers.get("HX-Request") != "true"
            or parts.netloc
            or parts.path != login_url
            or request.path == login_url
        ):
            return response
        # A fragment's own URL is no page to come back to, so return to the one it is part of. A
        # full page load through HTMX keeps the page that was asked for, and a redirect that carries
        # something else, such as the reason of an error, stays as it is.
        page = HtmxDetails(request).current_url_abs_path
        returns = REDIRECT_FIELD_NAME in parse_qs(parts.query)
        if page and returns and request.headers.get("HX-Request-Type") != "full":
            target = redirect_to_login(page, login_url).url
        # Changed in place: a new response would lose the cookies and the security headers that
        # other middleware has already put on this one.
        response.status_code = HTTPStatus.OK
        del response["Location"]
        response["HX-Redirect"] = target
        return response


class RejectNulMiddleware:
    """
    Answer 400 to a request with a NUL character in its path, query string, or form fields.

    PostgreSQL cannot store or compare text that holds one and raises an error, so ``?q=%00`` was a
    500 in every view that filters by a value from the request. SQLite accepts it, so development
    never showed this. No browser sends one: it only comes from scanners.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the next callable in the middleware chain."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Pass the request on; the check runs in ``process_view``."""
        return self.get_response(request)

    def process_view(self, request: HttpRequest, *_args: object) -> None:
        """
        Refuse the request when any text in it holds a NUL.

        Here rather than in ``__call__``, so that a form body is only read for a URL that exists.
        """
        for fields in (request.GET, request.POST):
            for name, values in fields.lists():
                if any("\x00" in text for text in (name, *map(str, values))):
                    msg = "NUL character in a request field"
                    raise BadRequest(msg)
        if "\x00" in request.path_info:
            msg = "NUL character in the request path"
            raise BadRequest(msg)
