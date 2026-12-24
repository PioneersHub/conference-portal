"""URL configuration for event_talks project."""

from functools import wraps
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.decorators import login_not_required
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.urls import include, path
from django.views.generic import TemplateView
from django.views.static import serve
from health_check.views import HealthCheckView

from events.views import service_worker, site_webmanifest
from users.views import set_language


if TYPE_CHECKING:
    from collections.abc import Callable


#: Checks cheap enough for the public, constantly probed /ht/. Mail is left out: it opens a real
#: SMTP or Mailgun connection on each hit, which would let anyone drive outbound mail-backend
#: connections and would flip the container to "unhealthy" during an unrelated ESP outage,
#: triggering false deploy rollbacks. Storage is left out too: it saves, reads and deletes a file
#: on each hit, so anyone could drive storage writes. Mail is monitored separately, and storage
#: has the staff-only /ht/storage/ below.
_PUBLIC_HEALTH_CHECKS = [
    "health_check.Cache",
    "health_check.Database",
    # 3rd party checks
    "health_check.contrib.psutil.Disk",
    "health_check.contrib.psutil.Memory",
]


class PublicHealthCheckView(HealthCheckView):
    """Tell anyone which checks pass, and leave paths, host names and errors to /ht/storage/."""

    def render_for_format(self, _format: str | None, status_code: int) -> HttpResponse:
        """Return JSON every time, so the library never parses a malformed Accept header."""
        states = {type(r.check).__name__: "failed" if r.error else "OK" for r in self.results}
        return JsonResponse(states, status=status_code)


def _staff_only_or_404(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """
    Serve *view* to staff only, and answer 404 to everyone else.

    Not ``staff_member_required``: it redirects a signed-in non-staff user to the admin login, and
    that redirect gives away the admin path that DJANGO_ADMIN_URL exists to hide. A 404 also keeps
    the endpoint itself out of sight.
    """

    @wraps(view)
    def wrapper(request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        # An anonymous visitor's user object has is_staff too, but the type stubs do not say so.
        if not getattr(request.user, "is_staff", False):
            raise Http404
        return view(request, *args, **kwargs)

    return login_not_required(wrapper)


urlpatterns = [
    # Honor DJANGO_ADMIN_URL so operators can relocate the admin off the well-known /admin/ path.
    path(settings.ADMIN_URL, admin.site.urls),
    # Language switcher endpoint. Wrapped in ``login_not_required`` so anonymous visitors on the
    # login page can switch language too (LoginRequiredMiddleware would otherwise block it).
    path("i18n/setlang/", set_language, name="set_language"),
    path("accounts/", include("users.urls")),
    path("talks/", include("talks.urls")),
    path("staffing/", include("staffing.urls")),
    path("site.webmanifest", site_webmanifest, name="site_webmanifest"),
    path("sw.js", service_worker, name="service_worker"),
    path(
        "",
        login_not_required(TemplateView.as_view(template_name="home.html")),
        name="home",
    ),
    path(
        "ht/",
        login_not_required(PublicHealthCheckView.as_view(checks=_PUBLIC_HEALTH_CHECKS)),
    ),
    # The full set behind a staff login, so storage health is still one request away.
    path(
        "ht/storage/",
        _staff_only_or_404(
            HealthCheckView.as_view(checks=[*_PUBLIC_HEALTH_CHECKS, "health_check.Storage"]),
        ),
    ),
]

if settings.DEBUG or settings.SERVE_STATIC_LOCALLY:  # pragma: no cover
    # Serve static and media files locally when in DEBUG mode or if explicitly enabled via env var.
    urlpatterns += [
        path(
            f"{settings.STATIC_URL.lstrip('/')}<path:path>",
            login_not_required(serve),
            {"document_root": settings.STATIC_ROOT},
        ),
        path(
            f"{settings.MEDIA_URL.lstrip('/')}<path:path>",
            login_not_required(serve),
            {"document_root": settings.MEDIA_ROOT},
        ),
    ]
