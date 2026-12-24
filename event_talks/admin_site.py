"""
The admin site, opened to talk editors as well as to people with staff status.

Django lets anyone with ``is_staff`` in and then decides per model. Someone who edits the talks of
one event needs neither that flag nor any of Django's permissions, which count for every event at
once: ``TalkAdmin`` shows them those talks, and every other model stays closed to them.

Nobody signs in here with a password. Django's own form accepts any number of wrong ones, while the
portal's login mails a code and is limited per address and per IP.
"""

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache


if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


class PortalAdminSite(AdminSite):
    """Django's admin site with the portal's login, and a second way in for talk editors."""

    @method_decorator(never_cache)
    @login_not_required
    def login(
        self,
        request: HttpRequest,
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """
        Send visitors to the portal's login instead of asking for a password.

        ``ADMIN_PASSWORD_LOGIN`` brings Django's form back, for the day no email gets out.
        """
        if settings.ADMIN_PASSWORD_LOGIN:
            return super().login(request, extra_context)
        index = reverse("admin:index", current_app=self.name)
        if self.has_permission(request):
            return HttpResponseRedirect(index)
        if request.user.is_authenticated:
            raise PermissionDenied
        # Importing this at the top would load the models while Django still collects the apps.
        from django.contrib.auth.views import redirect_to_login  # noqa: PLC0415

        # The portal's login checks this address before it sends anyone there.
        return redirect_to_login(request.GET.get(REDIRECT_FIELD_NAME) or index)

    def has_permission(self, request: HttpRequest) -> bool:
        """Return whether the visitor may open the admin at all."""
        if super().has_permission(request):
            return True
        user = request.user
        return bool(user.is_active and getattr(user, "edited_event_ids", None))


class PortalAdminConfig(AdminConfig):
    """Makes ``admin.site`` the site above."""

    default_site = "event_talks.admin_site.PortalAdminSite"
