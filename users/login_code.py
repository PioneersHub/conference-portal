"""
Sign-in codes for an address that has no account yet.

Anyone can type any address into the sign-in form. The account used to be created right there, so
bots left hundreds behind, each for an address nobody had proven. Now only the code goes out, and
the account is created once that code comes back.

allauth can carry a login without a user, but only to hide that the address is unknown: it mails no
code then. The two functions here fill that gap, and everything else stays allauth's.
"""

from typing import TYPE_CHECKING, cast

import structlog
from allauth.account.adapter import get_adapter
from allauth.account.internal.flows.login_by_code import LoginCodeVerificationProcess
from allauth.account.models import Login
from allauth.account.stages import LoginByCodeStage, LoginStageController
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from users.models import InvalidEmailError
from utils.email_utils import email_for_log


if TYPE_CHECKING:
    from django.http import HttpRequest

    from users.models import CustomUser


logger = structlog.get_logger(__name__)


class _NewAddressCodeProcess(LoginCodeVerificationProcess):  # type: ignore[misc]
    """The process of allauth, except that it mails the code although there is no user."""

    def send_by_email(self, email: str, skip_enumeration_mails: bool = False) -> None:  # noqa: FBT001, FBT002
        """Mail the same code message that an existing user gets."""
        del skip_enumeration_mails
        context = {
            "request": self.request,
            "code": self.generate_code(),
            "reauthentication": self.reauthentication,
        }
        get_adapter().send_mail("account/email/login_code", email, context)
        self.add_sent_message({"email": email, "recipient": email})


def send_code_to_new_address(request: HttpRequest, email: str) -> None:
    """
    Mail a login code to *email*, which has no account, and keep the login in the session.

    Mirrors ``LoginCodeVerificationProcess.initiate``, which always builds allauth's own process. So
    does allauth's code page: turning on ``ACCOUNT_LOGIN_BY_CODE_SUPPORTS_RESEND`` would need a
    change there too, or a new address would be told about a second mail that never goes out.
    """
    login = Login(email=email)
    login.state["stages"] = {"current": LoginByCodeStage.key}
    stage = LoginByCodeStage(LoginStageController(request, login), request, login)
    stage.state.update(_NewAddressCodeProcess.initial_state(user=None, email=email))
    stage.state["initiated_by_user"] = True
    process = _NewAddressCodeProcess(stage=stage)
    process.send()
    process.persist()


def account_for_proven_email(email: str) -> CustomUser:
    """
    Return the account for *email*, whose code was just confirmed, creating it if there is none.

    There can be one by now: made by a Discord login, by an administrator, or by the same person
    confirming a code in a second tab. The code proves the address, so that account is theirs.
    """
    UserModel = cast("type[CustomUser]", get_user_model())  # noqa: N806  # NOSONAR(S117)
    if user := UserModel.objects.for_login_email(email):
        return user
    try:
        # A savepoint, so losing a race against a second tab does not break the whole request.
        with transaction.atomic():
            user = UserModel.objects.create_user(email=email)
    except IntegrityError, InvalidEmailError:
        user = UserModel.objects.for_login_email(email)
        if user is None:
            raise
        return user
    logger.info("Created user account for a confirmed email", email=email_for_log(email))
    return user
