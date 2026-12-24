"""Utility functions for handling email addresses."""

import string
from smtplib import SMTPException
from typing import Final

from anymail.exceptions import AnymailError
from django.conf import settings
from django.utils.crypto import salted_hmac


#: Separates this use of the key from every other HMAC Django computes with it.
_HASH_SALT = "utils.email_utils.hash_email"

#: Lowercases A to Z only. ``str.lower`` also turns some other letters into ASCII, for example the
#: Kelvin sign into a plain k.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)

#: What sending an email can raise. ``UnicodeError`` is an address with a domain that mail servers
#: cannot be given.
MAIL_ERRORS: Final = (AnymailError, SMTPException, OSError, UnicodeError)


def is_same_address(first: str, second: str) -> bool:
    """
    Return whether two email addresses are the same, ignoring only the case of ASCII letters.

    Use it on every row an ``iexact`` lookup returns before trusting it. PostgreSQL also folds
    letters that only look alike, and somebody else can own the domain with the other letter.
    """
    return first.strip().translate(_ASCII_LOWER) == second.strip().translate(_ASCII_LOWER)


def hash_email(email: str) -> str:
    """
    Return a keyed SHA-256 hash (HMAC) of an email address, for logs.

    A plain SHA-256 is reversible for anyone with a list of candidate addresses, such as the
    attendee list: hash each one and look for matches. Keyed with ``LOG_EMAIL_HASH_KEY`` (or
    ``SECRET_KEY`` when that is unset), the hashes only match up for someone who also holds the key.
    The same address still always gives the same hash, so one person's log lines can be followed.

    The address is stripped and lowercased first, so a differently typed address of the same person
    does not look like someone else.
    """
    key = getattr(settings, "LOG_EMAIL_HASH_KEY", "") or settings.SECRET_KEY
    normalized = email.strip().lower()
    return salted_hmac(_HASH_SALT, normalized, secret=key, algorithm="sha256").hexdigest()


def email_for_log(email: str) -> str:
    """
    Return *email* as it may appear in a log line: hashed, unless ``LOG_EMAIL_HASH`` is off.

    The one place that reads the setting, so every log line follows it. Before, the login view
    honored ``LOG_EMAIL_HASH=False`` while the adapter and the add-email flow always hashed, so one
    login could not be followed through the log.
    """
    if getattr(settings, "LOG_EMAIL_HASH", True):
        return hash_email(email)
    return email


def _mask_token(s: str) -> str:
    """
    Mask middle of a token: a -> *, ab -> a*, abc+ -> a***c.

    >>> _mask_token("")
    ''
    >>> _mask_token("a")
    '*'
    >>> _mask_token("ab")
    'a*'
    >>> _mask_token("john")
    'j***n'
    """
    s = (s or "").strip()
    n = len(s)
    if n <= 0:
        return ""
    if n == 1:
        return "*"
    if n == 2:  # noqa: PLR2004
        return f"{s[0]}*"
    return f"{s[0]}***{s[-1]}"


def obfuscate_email(email: str) -> str:
    """
    Lightly obfuscate an email address (mask local and part of domain).

    >>> obfuscate_email("")
    ''
    >>> obfuscate_email("notanemail")
    'n***l'
    >>> obfuscate_email("a@b.com")
    '*@*.com'
    >>> obfuscate_email("ab@xy.org")
    'a*@x*.org'
    >>> obfuscate_email("john.doe@example.com")
    'j***e@e***e.com'
    >>> obfuscate_email("user@mail.example.co.uk")
    'u***r@c*.uk'
    """
    value = (email or "").strip()
    if not value:
        return ""

    local, sep, domain = value.partition("@")
    if not sep:
        return _mask_token(value)

    masked_local = _mask_token(local)

    # Mask domain: keep TLD, mask SLD; ignore deeper subdomains for simplicity
    labels = domain.split(".")
    min_labels_for_tld = 2
    if len(labels) >= min_labels_for_tld:
        masked_domain = f"{_mask_token(labels[-2])}.{labels[-1]}"
    else:
        masked_domain = _mask_token(domain)

    return f"{masked_local}@{masked_domain}"
