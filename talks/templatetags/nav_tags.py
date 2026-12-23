"""
Template tags for the mobile tab bar.

Conference attendees are mostly on phones, so below the ``md`` breakpoint the primary navigation is
a fixed bottom tab bar instead of the header links. Which tabs exist depends on the visitor, and
which one is marked current depends on the view being rendered, so both live here rather than in a
pile of ``{% if %}`` branches in the template.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from django import template
from django.urls import reverse
from django.utils.translation import gettext as _

from staffing.access import staffing_home
from talks.attendance import saved_filter


if TYPE_CHECKING:
    from django.http import HttpRequest

    from users.models import CustomUser


register = template.Library()


@dataclass(frozen=True)
class NavItem:
    """One tab: where it goes, which icon it draws, and whether it is the current one."""

    label: str
    url: str
    icon: str
    is_active: bool


# Views that belong to a tab. Drilling into a talk or its Q&A keeps the Talks tab marked, the way a
# native tab bar keeps highlighting the tab you came from.
_TALK_VIEWS = frozenset(
    {
        "talk_list",
        "talk_detail",
        "talk_redirect",
        "talk_questions",
        "question_redirect",
        "question_create",
        "question_edit",
    },
)
_ACCOUNT_VIEWS = frozenset(
    {
        "account_confirm_login_code",
        "account_login",
        "account_logout",
        "account_request_login_code",
        "add_email",
        "confirm_add_email",
        "delete_account",
        "socialaccount_connections",
        "user_profile",
    },
)


def _current_view_name(request: HttpRequest) -> str:
    """Return the url_name being rendered, or "" when there is no match (error pages)."""
    match = request.resolver_match
    return match.url_name or "" if match else ""


def build_nav_items(request: HttpRequest, *, has_public_event: bool) -> list[NavItem]:
    """
    Build the tab list for this visitor, capped at 5 tabs so 360px phones stay comfortable.

    Talks, Schedule, and Saved are hidden from a logged-out visitor when no event is public, for
    the same reason the header hides them: those links would lead to an empty page. Volunteers
    replace Home with Staffing (Home stays one tap away via the navbar logo) so the bar never grows
    to six cramped tabs.
    """
    view_name = _current_view_name(request)
    saved_only = bool(saved_filter(request))
    authenticated = request.user.is_authenticated
    is_volunteer = bool(getattr(request.user, "volunteers_at_any_event", False))

    items: list[NavItem] = []
    if not is_volunteer:
        items.append(NavItem(_("Home"), reverse("home"), "home", view_name == "home"))

    if authenticated or has_public_event:
        items += [
            NavItem(
                _("Talks"),
                reverse("talk_list"),
                "rectangle-stack",
                view_name in _TALK_VIEWS and not saved_only,
            ),
            NavItem(_("Schedule"), reverse("schedule"), "calendar", view_name == "schedule"),
        ]

    if is_volunteer:
        items.append(
            NavItem(
                _("Staffing"),
                staffing_home(cast("CustomUser", request.user)),
                "check-circle",
                view_name.startswith("staffing_"),
            ),
        )

    if authenticated or has_public_event:
        items.append(
            NavItem(
                _("Saved"),
                f"{reverse('talk_list')}?saved=1",
                "bookmark",
                view_name == "talk_list" and saved_only,
            ),
        )

    if authenticated:
        items.append(
            NavItem(
                _("Profile"),
                reverse("user_profile"),
                "user-circle",
                view_name in _ACCOUNT_VIEWS,
            ),
        )
    else:
        items.append(
            NavItem(
                _("Sign in"),
                reverse("account_login"),
                "user-circle",
                view_name in _ACCOUNT_VIEWS,
            ),
        )

    return items


@register.inclusion_tag("partials/bottom_nav.html", takes_context=True)
def bottom_nav(context: template.Context) -> dict[str, list[NavItem]]:
    """Render the mobile tab bar."""
    has_public_event = bool(context.get("has_public_event"))
    return {"nav_items": build_nav_items(context["request"], has_public_event=has_public_event)}
