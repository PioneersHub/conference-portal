"""
URL configuration for the staffing app.

``LoginRequiredMiddleware`` gates everything here: no staffing page is public. The views also check
that the visitor is a volunteer, per event, so this file is not the only thing holding them shut.
"""

from django.contrib.auth.decorators import login_not_required
from django.urls import path, register_converter

from . import (
    views,
    views_allocation,
    views_availability,
    views_checkin,
    views_ical,
    views_swaps,
)


class DutyKindConverter:
    """Matches the kind of a duty in a URL: "talk" or "shift"."""

    regex = "talk|shift"

    def to_python(self, value: str) -> str:
        """Return the kind as it is."""
        return value

    def to_url(self, value: str) -> str:
        """Return the kind as it is."""
        return value


register_converter(DutyKindConverter, "duty")


urlpatterns = [
    path("", views.staffing_grid_view, name="staffing_grid"),
    path("mine/", views.mine_view, name="staffing_mine"),
    path(
        "<duty:kind>/<int:duty_id>/roles/<int:role_id>/slots/<int:slot_index>/edit/",
        views.slot_editor_view,
        name="staffing_slot_editor",
    ),
    path(
        "<duty:kind>/<int:duty_id>/roles/<int:role_id>/slots/<int:slot_index>/assign/",
        views.assign_view,
        name="staffing_assign",
    ),
    path(
        "<duty:kind>/<int:duty_id>/roles/<int:role_id>/ask/",
        views.ask_view,
        name="staffing_ask",
    ),
    path(
        "<duty:kind>/<int:duty_id>/roles/<int:role_id>/take-back/",
        views.take_back_view,
        name="staffing_take_back",
    ),
    path("asks/<int:ask_id>/move/", views.move_ask_view, name="staffing_move_ask"),
    path("<duty:kind>/<int:duty_id>/choice/", views.choice_view, name="staffing_choice"),
    path(
        "assignments/<int:assignment_id>/give-up/",
        views.give_up_view,
        name="staffing_give_up",
    ),
    path(
        "assignments/<int:assignment_id>/swap/",
        views_swaps.offer_swap_view,
        name="staffing_swap_offer",
    ),
    path("swaps/<int:swap_id>/accept/", views_swaps.accept_swap_view, name="staffing_swap_accept"),
    path("swaps/<int:swap_id>/cancel/", views_swaps.cancel_swap_view, name="staffing_swap_cancel"),
    path(
        "<duty:kind>/<int:duty_id>/roles/<int:role_id>/slots/<int:slot_index>/take/",
        views.take_view,
        name="staffing_take",
    ),
    path(
        "assignments/<int:assignment_id>/lock/",
        views_allocation.toggle_lock_view,
        name="staffing_lock",
    ),
    path("availability/", views_availability.availability_view, name="staffing_availability"),
    path("availability/day/", views_availability.day_view, name="staffing_availability_day"),
    path("availability/level/", views_availability.level_view, name="staffing_availability_level"),
    path(
        "availability/profile/",
        views_availability.profile_view,
        name="staffing_availability_profile",
    ),
    path("allocation/", views_allocation.allocation_view, name="staffing_allocation"),
    path("allocation/run/", views_allocation.start_run_view, name="staffing_allocation_run"),
    path(
        "allocation/runs/<int:run_id>/",
        views_allocation.run_detail_view,
        name="staffing_allocation_detail",
    ),
    path(
        "allocation/runs/<int:run_id>/apply/",
        views_allocation.apply_run_view,
        name="staffing_allocation_apply",
    ),
    path(
        "allocation/runs/<int:run_id>/discard/",
        views_allocation.discard_run_view,
        name="staffing_allocation_discard",
    ),
    path("check-in/", views_checkin.checkin_board_view, name="staffing_checkin"),
    path(
        "assignments/<int:assignment_id>/check-in/",
        views_checkin.toggle_checkin_view,
        name="staffing_checkin_toggle",
    ),
    path(
        "rooms/<int:room_id>/capacity/",
        views_checkin.set_room_capacity_view,
        name="staffing_room_capacity",
    ),
    # Calendar feed: calendar clients poll without session cookies, so the feed URL uses a
    # revocable signed token while rotation and revocation stay behind login.
    path(
        "calendar/<str:signed_token>.ics",
        login_not_required(views_ical.calendar_feed_view),
        name="staffing_calendar_feed",
    ),
    path("calendar/rotate/", views_ical.calendar_rotate_view, name="staffing_calendar_rotate"),
    path("calendar/revoke/", views_ical.calendar_revoke_view, name="staffing_calendar_revoke"),
]
