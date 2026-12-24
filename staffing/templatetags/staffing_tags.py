"""Template tags and filters for the staffing pages and the menus that lead to them."""

from typing import TYPE_CHECKING

from django import template
from django.utils.translation import gettext as _

from staffing import access, services


if TYPE_CHECKING:
    from staffing.duties import Duty
    from users.models import CustomUser


register = template.Library()


@register.simple_tag(takes_context=True)
def staffing_home(context: template.Context) -> str:
    """Return the staffing page the menus lead the visitor to."""
    return access.staffing_home(context["request"].user)


@register.filter
def staff_name(user: CustomUser, viewer_is_admin: bool) -> str:  # noqa: FBT001
    """
    Return a volunteer's name as another viewer may see it.

    Administrators see the email of someone who set no name, because they have to reach that person.
    Other volunteers see it masked: being on the same rota is no reason to learn each other's
    addresses.
    """
    return user.label(obfuscate=not viewer_is_admin)


@register.filter
def duty_label(duty: Duty, viewer: CustomUser) -> str:
    """Name a duty as *viewer* may see it: a manager does not learn the title of a hidden talk."""
    return services.label_for(viewer, duty)


@register.filter
def duration(minutes: int | None) -> str:
    """
    Return a number of minutes as people read a duration: "45 min", "3 h", or "6 h 45 min".

    Loads of several hours are hard to compare as "405 min" and "360 min".
    """
    hours, rest = divmod(int(minutes or 0), 60)
    if not hours:
        return _("%(minutes)s min") % {"minutes": rest}
    if not rest:
        return _("%(hours)s h") % {"hours": hours}
    return _("%(hours)s h %(minutes)s min") % {"hours": hours, "minutes": rest}
