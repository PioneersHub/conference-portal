"""Sending one email to one volunteer, in the language they chose."""

import smtplib
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import translation


if TYPE_CHECKING:
    from collections.abc import Callable

    from users.models import CustomUser


class DeliveryError(Exception):
    """The mail server refused an email or broke off."""


def send_to_volunteer(
    user: CustomUser,
    template: str,
    context: dict[str, Any],
    subject: Callable[[], str],
) -> None:
    """
    Render ``staffing/email/{template}`` as text and HTML and send it to *user*.

    *subject* is called, not passed as text, so that it is translated into the volunteer's language
    and not into that of whoever caused the email. Raises ``DeliveryError`` in place of the errors
    of ``smtplib``: those quote the address, and their text would carry it into the logs.
    """
    language = user.preferred_language
    with translation.override(language) if language else nullcontext():
        context = {**context, "user": user}
        try:
            send_mail(
                subject(),
                render_to_string(f"staffing/email/{template}.txt", context),
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                html_message=render_to_string(f"staffing/email/{template}.html", context),
            )
        except smtplib.SMTPException as error:
            raise DeliveryError(type(error).__name__) from None
