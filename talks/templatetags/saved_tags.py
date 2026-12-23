"""Template tags for the bookmark and "Attend" buttons of a talk."""

from typing import TYPE_CHECKING, Any

from django import template
from django.utils.translation import gettext as _

from talks.attendance import CLASH_SCOPE_TALK


if TYPE_CHECKING:
    from django.template import Context

    from talks.models import Talk


register = template.Library()


@register.filter
def is_in(value: Any, container: Any) -> bool:
    """
    Return True if *value* is in *container*.

    Usage::

        {% load saved_tags %}
        {{ talk.pk|is_in:saved_talk_ids }}
    """
    try:
        return value in container
    except TypeError:
        return False


@register.simple_tag(takes_context=True)
def going_label(context: Context, talk: Talk, is_going: bool) -> str:  # noqa: FBT001
    """
    Return the text of the "Attend" button of *talk*, or an empty string when it has none.

    The words fit people in the room and people who follow the stream, and they change once the talk
    is over. A past talk offers the button on its own page only, unless it is already marked: on
    each card of an archive it would be noise. ``keep_going_button`` is set by ``toggle_going``.
    """
    if talk.is_scheduled and not talk.can_be_attended():
        if is_going:
            return _("Attended")
        on_own_page = context.get("clash_scope") == CLASH_SCOPE_TALK
        return _("I attended") if on_own_page or context.get("keep_going_button") else ""
    if is_going:
        return _("Attending")
    return _("Attend") if talk.is_scheduled else ""
