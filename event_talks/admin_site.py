"""
The admin site, opened to talk editors as well as to people with staff status.

Django lets anyone with ``is_staff`` in and then decides per model. Someone who edits the talks of
one event needs neither that flag nor any of Django's permissions, which count for every event at
once: ``TalkAdmin`` shows them those talks, and every other model stays closed to them.
"""

from typing import TYPE_CHECKING

from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig


if TYPE_CHECKING:
    from django.http import HttpRequest


class PortalAdminSite(AdminSite):
    """Django's admin site with a second way in, for talk editors."""

    def has_permission(self, request: HttpRequest) -> bool:
        """Return whether the visitor may open the admin at all."""
        if super().has_permission(request):
            return True
        user = request.user
        return bool(user.is_active and getattr(user, "edited_event_ids", None))


class PortalAdminConfig(AdminConfig):
    """Makes ``admin.site`` the site above."""

    default_site = "event_talks.admin_site.PortalAdminSite"
