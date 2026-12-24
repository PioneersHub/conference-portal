"""Template tag for what a sign-in changed about someone's access."""

from typing import TYPE_CHECKING, Any

from django import template


if TYPE_CHECKING:
    from django.template.context import RequestContext


register = template.Library()

# Names of the events that a sign-in has just ended the access to.
ENDED_ACCESS_KEY = "ended_access"


@register.simple_tag(takes_context=True)
def pop_ended_access(context: RequestContext) -> list[str]:
    """
    Return the events to tell the signed-in user about, once.

    Kept in the session and not as a message: messages live in a cookie that survives a sign-out, so
    on a shared browser the next person would read them. Pages also show messages in places of their
    own, where this one would appear a second time.
    """
    session: Any = getattr(context.get("request"), "session", None)
    if session is None or ENDED_ACCESS_KEY not in session:
        return []
    names: list[str] = session.pop(ENDED_ACCESS_KEY)
    return names
