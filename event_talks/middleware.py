"""Project-wide middleware that does not belong to one app."""

from typing import TYPE_CHECKING

from django.core.exceptions import BadRequest
from django.utils.cache import patch_cache_control, patch_vary_headers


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
