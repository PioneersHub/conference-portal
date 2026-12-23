"""Utilities for the talks app."""

from datetime import date, datetime
from typing import TYPE_CHECKING, cast

from django.db.models import Q
from django.http import HttpRequest

from .models import Talk


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser
    from django_htmx.middleware import HtmxDetails


class HtmxHttpRequest(HttpRequest):
    """An ``HttpRequest`` as ``HtmxMiddleware`` leaves it, for the type checker."""

    htmx: HtmxDetails


def htmx_details(request: HttpRequest) -> HtmxDetails:
    """Return the HTMX headers of *request*, as ``django-htmx`` parsed them."""
    return cast("HtmxHttpRequest", request).htmx


def wants_htmx_fragment(request: HttpRequest) -> bool:
    """
    Return True when HTMX sent *request* and will swap the answer into part of the page.

    htmx 4 also sends ``HX-Request`` when it needs a whole page: to restore a history entry, which
    it swaps into the body, and for a control with ``hx-select``, which picks its part out of the
    page. It marks those with ``HX-Request-Type: full``, and a fragment there would replace the
    whole body or leave nothing to select.
    """
    details = htmx_details(request)
    return bool(details) and details.request_type != "full"


def htmx_target_id(request: HttpRequest) -> str:
    """
    Return the id of the element that HTMX will swap the response into, or an empty string.

    htmx 4 names the target as ``tag#id`` in ``HX-Target``, for example ``button#sched-save-12``.
    """
    target = htmx_details(request).target or ""
    return target.partition("#")[2]


def parse_iso_date(value: str | None) -> date | None:
    """
    Parse a ``YYYY-MM-DD`` string into a date, returning None on empty or malformed input.

    Shared by the talk-list, schedule, and chair views so they all reject bad ?date params the same
    way (previously each had its own copy, one of which caught a different exception set).
    """
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()  # noqa: DTZ007
    except ValueError, TypeError:
        return None


def get_talk_by_id_or_pretalx(
    talk_id: str,
    *,
    user: AbstractBaseUser | AnonymousUser | None = None,
) -> Talk | None:
    """
    Return a Talk by primary key or Pretalx ID.

    Try to interpret `talk_id` as the model primary key. If that fails or no Talk exists with that
    pk, fall back to checking the `pretalx_link`.

    The queryset is always scoped through ``accessible_to``, including when *user* is ``None``
    (treated as anonymous), which prevents cross-event information disclosure: a 302 rather than a
    404 would reveal that a talk exists. There is deliberately no unscoped branch, so a caller that
    wants every talk has to reach for ``Talk.objects`` and say so.
    """
    qs = Talk.objects.accessible_to(user)

    # Try to interpret as primary key
    try:
        pk = int(talk_id)
    except TypeError, ValueError:
        pk = None

    if pk is not None:
        talk = qs.filter(pk=pk).first()
        if talk:
            return talk

    # Fallback: match the Pretalx code exactly. A ``contains`` lookup matched by prefix, so ``AB``
    # opened the first talk whose code merely starts with it, and was case-sensitive on PostgreSQL.
    return qs.filter(pretalx_code_q(talk_id)).first()


def pretalx_code_q(code: str) -> Q:
    """
    Return a Q matching talks whose Pretalx code is exactly *code*, case-insensitively.

    Matches the stored ``Talk.pretalx_code``, which the unique index on ``Upper(pretalx_code)``
    serves. An empty *code* matches nothing, so callers can OR this in without widening their
    queryset.
    """
    if not code:
        return Q(pk__in=())
    return Q(pretalx_code__iexact=code)
