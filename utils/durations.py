"""Durations in the form people read them."""

_SECONDS_PER_MINUTE = 60


def minutes_for_display(seconds: float) -> int | float:
    """Return *seconds* in minutes with at most one decimal, and none for a whole number."""
    minutes = round(seconds / _SECONDS_PER_MINUTE, 1)
    return int(minutes) if minutes.is_integer() else minutes
