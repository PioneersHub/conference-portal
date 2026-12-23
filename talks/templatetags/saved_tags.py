"""Template tags for the bookmark and "Attend" buttons of a talk."""

from typing import TYPE_CHECKING, Any

from django import template
from django.utils.translation import gettext as _


if TYPE_CHECKING:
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


@register.simple_tag
def going_label(talk: Talk, is_going: bool) -> str:  # noqa: FBT001
    """
    Return the text of the "Attend" button of *talk*, or an empty string when it has none.

    The words fit people in the room and people who follow the stream, and they change once the talk
    is over. A talk without a slot has the button only while it is marked, to take the mark back.
    """
    if talk.is_scheduled and not talk.can_be_attended():
        return _("Attended") if is_going else _("I attended")
    if is_going:
        return _("Attending")
    return _("Attend") if talk.is_scheduled else ""
