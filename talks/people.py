"""
Link the speaker profiles of one human being, without merging them.

A speaker has a ``Speaker`` row for each event. Linked rows share a ``Person``. The import links the
profiles of one Pretalx account by itself. Everything else is linked by hand: somebody may use a new
account for the next event, and two people can have the same name.
"""

import unicodedata
from collections import defaultdict
from functools import partial
from typing import TYPE_CHECKING

from django.db import connection, transaction
from django.db.models import Count, Q

from .models import Person, Speaker


if TYPE_CHECKING:
    from collections.abc import Collection

    from events.models import Event


def comparable_name(name: str) -> str:
    """Return *name* without accents, capitals, and extra spaces, to compare it with others."""
    letters = unicodedata.normalize("NFKD", name)
    plain = "".join(char for char in letters if not unicodedata.combining(char))
    return " ".join(plain.casefold().split())


def same_name_not_linked() -> list[int]:
    """Return the ids of the profiles that share a name with one they are not linked to."""
    groups: defaultdict[str, dict[int, int | None]] = defaultdict(dict)
    for pk, name, person_id in Speaker.objects.values_list("pk", "name", "person_id"):
        groups[comparable_name(name)][pk] = person_id
    found: list[int] = []
    for group in groups.values():
        people = set(group.values())
        all_linked = None not in people and len(people) == 1
        if len(group) > 1 and not all_linked:
            found.extend(group)
    return found


# Any number that nothing else in the app uses: the import locks a 64-bit hash of an event slug.
LINK_LOCK_KEY = 20261223


def _lock_links() -> None:
    """
    Let one transaction at a time change links; the next one waits for it to finish.

    One change can touch every profile of several people. Two changes at once could block each
    other, or each leave the last profile of a person to the other. SQLite has one writer at a time
    anyway.
    """
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LINK_LOCK_KEY])


@transaction.atomic
def link_profiles(speaker_ids: Collection[int]) -> list[Speaker]:
    """
    Link the given profiles, and return every profile the person has now.

    A profile that is already linked brings its other profiles along: if A and B are the same
    person, and B and C are too, then so are A and C. Links nothing and returns an empty list when
    fewer than two of the profiles exist.
    """
    _lock_links()
    chosen = dict(Speaker.objects.filter(pk__in=speaker_ids).values_list("pk", "person_id"))
    if len(chosen) < 2:  # noqa: PLR2004
        return []
    known = sorted({person_id for person_id in chosen.values() if person_id is not None})
    person_id = known[0] if known else Person.objects.create().pk
    Speaker.objects.filter(Q(pk__in=chosen) | Q(person_id__in=known)).update(person_id=person_id)
    _delete_needless_people()
    return list(Speaker.objects.filter(person_id=person_id).order_by("name", "pk"))


#: What is only known here, not on Pretalx, so a new profile takes it from an older one.
_KEPT_HERE = ("user_id", "gender", "gender_self_description", "pronouns")


@transaction.atomic
def link_new_profiles(event: Event, codes: Collection[str]) -> None:
    """
    Link the new profiles of *event* to the older ones of the same Pretalx account.

    Only for profiles that were just created. Later runs leave them alone, so a link that an
    administrator removed does not come back.

    Call it through ``link_after_commit``. Inside the transaction that wrote the profiles, it would
    wait for whoever changes links by hand, while they wait for those profiles.
    """
    # First, so that of two imports with the same new speaker, the second one sees both profiles.
    _lock_links()
    older: defaultdict[str, list[Speaker]] = defaultdict(list)
    for speaker in Speaker.objects.filter(pretalx_id__in=codes).exclude(event=event).order_by("pk"):
        older[speaker.pretalx_id].append(speaker)
    for new in Speaker.objects.filter(event=event, pretalx_id__in=older):
        known = older[new.pretalx_id]
        # The newest one with something to take over. Another new one can still be empty.
        filled = (one for one in reversed(known) if any(getattr(one, name) for name in _KEPT_HERE))
        if source := next(filled, None):
            for field in _KEPT_HERE:
                setattr(new, field, getattr(source, field))
            new.save(update_fields=_KEPT_HERE)
        link_profiles([new.pk, *(speaker.pk for speaker in known)])


def link_after_commit(event: Event | None, codes: Collection[str]) -> None:
    """Run ``link_new_profiles`` once the profiles with these Pretalx codes are saved."""
    if event is not None and codes:
        transaction.on_commit(partial(link_new_profiles, event, frozenset(codes)))


@transaction.atomic
def unlink_profiles(speaker_ids: Collection[int]) -> int:
    """Take the given profiles out of their links, and return how many were linked."""
    _lock_links()
    count = Speaker.objects.filter(pk__in=speaker_ids, person__isnull=False).update(person=None)
    _delete_needless_people()
    return count


@transaction.atomic
def remove_needless_people() -> None:
    """Delete the people who have fewer than two profiles: they link nothing."""
    _lock_links()
    _delete_needless_people()


def _delete_needless_people() -> None:
    needless = Person.objects.annotate(profile_count=Count("profiles")).filter(profile_count__lt=2)
    Person.objects.filter(pk__in=list(needless.values_list("pk", flat=True))).delete()
