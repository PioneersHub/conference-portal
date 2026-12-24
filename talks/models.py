"""
Conference talk management module for the event talks site.

This module provides the Talk model for storing and managing conference talks, including their
metadata, scheduling information, and video links.
"""

import re
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, Self
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import models
from django.db.models import Avg, Count, Q
from django.db.models.functions import Upper
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from events.models import PUBLICLY_LISTED_VISIBILITIES, Event
from talks.types import MAX_PRETALX_CODE_LENGTH, RatingStats, VideoProvider
from talks.validators import validate_video_link
from utils.url import add_query_param, embeddable_video_url, is_vimeo_url, is_youtube_url


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser
    from django_stubs_ext.db.models.manager import RelatedManager


# Constants
EMPTY_TRACK_NAME = "No track"
LIGHTNING_TRACK_NAME = "Lightning Talks"
FAR_FUTURE = datetime(2050, 1, 1, 0, 0, 0, tzinfo=UTC)
#: What a Pretalx submission code looks like: letters, digits, hyphens and underscores.
_PRETALX_CODE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
#: How close to its start a talk stops counting as upcoming, and how long after its end it still
#: counts as current (``Talk.get_timing``).
TIMING_MARGIN = timedelta(minutes=5)
MAX_PRETALX_ID_LENGTH = 50
MAX_PRONOUNS_LENGTH = 50
MAX_ROOM_NAME_LENGTH = 50
MAX_SPEAKER_NAME_LENGTH = 200
MAX_TALK_TITLE_LENGTH = 250
MAX_TRACK_NAME_LENGTH = 100
# Image URLs from Pretalx can be signed CDN or Gravatar links, far past URLField's default of 200.
MAX_IMAGE_URL_LENGTH = 2048


# Capacity status resets to "open" after 90 minutes so forgotten "Full" flags auto-expire.
ROOM_CAPACITY_STATUS_TTL = timedelta(minutes=90)


class Room(models.Model):
    """Represents a conference room where talks take place."""

    class CapacityStatus(models.TextChoices):
        """Live occupancy level set by room volunteers during the conference."""

        OPEN = "open", _("Open")
        FILLING = "filling", _("Filling up")
        FULL = "full", _("Full")

    # Rooms are event-scoped: the same physical room reused across events is a separate Room row per
    # event. on_delete=PROTECT so an event with rooms can't be deleted out from under its
    # talks/streamings; you reassign or remove rooms explicitly first.
    # Required: every room belongs to an event (migrations 0024 add it nullable, 0025 backfill
    # existing rows, 0027 tighten to NOT NULL).
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.PROTECT,
        related_name="rooms",
        help_text=_("Event this room belongs to"),
    )

    # Unique per event (see Meta.constraints), not globally: the same room name can exist under
    # different events.
    name = models.CharField(
        max_length=MAX_ROOM_NAME_LENGTH,
        help_text=_("Name of the room"),
    )

    # Stable Pretalx room id (the integer ``slot.room.id``). Null for manually created or legacy
    # rooms; the importer stamps it lazily on the next sync. This is the match key that lets a room
    # renamed on Pretalx be renamed in place instead of duplicated.
    pretalx_id = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Stable Pretalx room id (slot.room.id); null for manual/legacy rooms"),
    )

    description = models.TextField(
        blank=True,
        help_text=_("Description of the room"),
    )

    capacity = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Maximum number of people that can fit in the room"),
    )

    slido_link = models.URLField(
        blank=True,
        default="",
        help_text=_(
            "Link to Slido for this room. Whoever may see the talk sees it, also without a login.",
        ),
    )

    capacity_status: models.CharField[str, str] = models.CharField(
        max_length=16,
        choices=CapacityStatus.choices,
        default=CapacityStatus.OPEN,
        db_default=CapacityStatus.OPEN,
        help_text=_("Live room fullness reported by room volunteers"),
    )

    capacity_status_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("When capacity_status was last changed; stale flags expire automatically"),
    )

    streamings: RelatedManager[Streaming]
    talks: RelatedManager[Talk]

    class Meta:
        """Metadata for the Room model."""

        verbose_name = _("Room")
        verbose_name_plural = _("Rooms")
        # Group by event then name so duplicate names across events don't interleave.
        ordering: ClassVar[list[str]] = ["event", "name"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            # Room names are unique within an event, not globally.
            models.UniqueConstraint(
                fields=["event", "name"],
                name="uniq_room_event_name",
            ),
            # At most one room per Pretalx id per event. Partial so legacy/manual rooms (pretalx_id
            # IS NULL) don't collide with each other.
            models.UniqueConstraint(
                fields=["event", "pretalx_id"],
                condition=Q(pretalx_id__isnull=False),
                name="uniq_room_event_pretalx_id",
            ),
        ]

    def __str__(self) -> str:
        """Return the room name."""
        return self.name

    @property
    def live_capacity_status(self) -> str:
        """Return the active capacity status, reverting to ``open`` once the flag goes stale."""
        if (
            self.capacity_status != self.CapacityStatus.OPEN
            and self.capacity_status_updated_at is not None
            and timezone.now() - self.capacity_status_updated_at <= ROOM_CAPACITY_STATUS_TTL
        ):
            return self.capacity_status
        return self.CapacityStatus.OPEN

    @property
    def live_capacity_label(self) -> str:
        """Return a display label when the room is filling or full, or "" when open."""
        status = self.live_capacity_status
        if status == self.CapacityStatus.OPEN:
            return ""
        return str(self.CapacityStatus(status).label)

    @classmethod
    def resolve_for_event(
        cls,
        *,
        event: Event | None,
        pretalx_id: int | None,
        name: str,
    ) -> Room | None:
        """
        Find the local Room for a Pretalx room within an event, without writing.

        Match order: ``(event, pretalx_id)`` first (the stable key that survives a rename), then
        ``(event, name)`` for legacy rows that predate id-keying. Returns ``None`` on a miss. This
        is the single matcher shared by the importer and the apply step so both behave identically;
        it never creates or mutates a row.
        """
        if pretalx_id is not None:
            match = cls.objects.filter(event=event, pretalx_id=pretalx_id).first()
            if match is not None:
                return match
        if name:
            return cls.objects.filter(event=event, name=name).first()
        return None


class Streaming(models.Model):
    """Represents a video streaming session for a room."""

    room = models.ForeignKey(
        Room,
        on_delete=models.CASCADE,
        related_name="streamings",
        help_text=_("Room where the streaming takes place"),
    )

    start_time = models.DateTimeField(
        help_text=_("When the streaming starts"),
    )

    end_time = models.DateTimeField(
        help_text=_("When the streaming ends"),
    )

    # Same allowlist as ``Talk.video_link``. ``Talk.get_video_link`` falls back to this value when
    # the talk carries no link of its own, and the result goes straight into the detail page's
    # iframe src, so about half the URLs that end up framed arrive through here. Validating only
    # the talk field left the allowlist enforced on one of the two paths to the same iframe.
    video_link = models.URLField(
        validators=[validate_video_link],
        help_text=_("Link to the streaming"),
    )

    transcription_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Link to the transcription page for talks in this streaming session."),
    )

    class Meta:
        """Metadata for the Streaming model."""

        verbose_name = _("Streaming")
        verbose_name_plural = _("Streamings")
        ordering: ClassVar[list[str]] = ["start_time"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["room", "start_time"]),
            models.Index(fields=["room", "end_time"]),
        ]
        constraints: ClassVar[list[models.CheckConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(start_time__lt=models.F("end_time")),
                name="streaming_start_before_end",
            ),
        ]

    def __str__(self) -> str:
        """Return a string representation of the streaming."""
        local_start = timezone.localtime(self.start_time).strftime("%b %d, %Y %H:%M")
        local_end = timezone.localtime(self.end_time).strftime("%b %d, %Y %H:%M (%Z)")
        return f"Streaming for {self.room.name} from {local_start} to {local_end}"

    def clean(self) -> None:
        """Validate that this streaming doesn't overlap with another for the same room."""
        super().clean()
        # Without a room there is nothing to overlap with, and reading ``self.room`` would raise.
        # The missing room is reported as a field error by full_clean() already.
        if self.room_id and self.start_time and self.end_time:
            overlapping = Streaming.objects.filter(
                room_id=self.room_id,
                start_time__lt=self.end_time,
                end_time__gt=self.start_time,
            )

            # Exclude self when updating
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)

            if overlapping.exists():
                raise ValidationError(
                    _("This streaming overlaps with another streaming for the same room."),
                )

    def is_active(self) -> bool:
        """Check if the streaming is happening now."""
        now = timezone.now()
        return self.start_time <= now <= self.end_time


class Person(models.Model):
    """
    Joins the speaker profiles of one human being.

    A speaker has one ``Speaker`` row per event. Each row keeps its own biography and photo, and the
    import goes on updating it by its ``pretalx_id``. This record only says that they belong
    together. It has no name of its own, because a second copy of the name could go out of date.

    ``talks.people`` makes and removes these links.
    """

    created_at = models.DateTimeField(auto_now_add=True)

    profiles: RelatedManager[Speaker]

    class Meta:
        """Metadata for the Person model."""

        verbose_name = _("Person")
        verbose_name_plural = _("People")

    def __str__(self) -> str:
        """Return the number of the record, the only thing it knows by itself."""
        return f"Person {self.pk}"


class Speaker(models.Model):
    """
    Represents a speaker at one conference.

    Somebody who speaks at two events has two of these. The biography usually fits one event, and a
    new one for next year must neither replace that of last year nor show before that event is
    public. ``Person`` links them.
    """

    class Gender(models.TextChoices):
        """Enumeration of gender options available for speakers."""

        MAN = "M", _("Man")
        WOMAN = "W", _("Woman")
        NON_BINARY = "NB", _("Non-binary")
        GENDERQUEER = "GQ", _("Genderqueer")
        SELF_DESCRIBE = "SD", _("Self-describe")
        PREFER_NOT_TO_SAY = "NS", _("Prefer not to say")

    name = models.CharField(
        max_length=MAX_SPEAKER_NAME_LENGTH,
        help_text=_("Full name of the speaker"),
    )

    biography = models.TextField(
        blank=True,
        help_text=_("Biography of the speaker"),
    )

    avatar = models.URLField(
        max_length=MAX_IMAGE_URL_LENGTH,
        blank=True,
        help_text=_("URL to the speaker's avatar image"),
    )

    # Our own copy of the picture behind ``avatar``, made by _pretalx/photos.py. Pretalx deletes the
    # old file when it replaces one, and then the pages of past events would lose their photos.
    # Both columns also have a default in the database: after a rollback, the older version of the
    # app still adds speakers to the newer table, and does not know these columns.
    photo = models.ImageField(
        upload_to="speaker_photos/",
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    # The ``avatar`` value the copy was made from. When they differ, the copy is out of date.
    photo_source: models.URLField[str, str] = models.URLField(
        max_length=MAX_IMAGE_URL_LENGTH,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )

    gender = models.CharField(
        max_length=2,
        choices=Gender.choices,
        blank=True,
        help_text=_("Gender identity (optional)"),
    )

    gender_self_description = models.CharField(
        max_length=100,
        blank=True,
        help_text=_("If you selected 'Self-describe', please specify your gender identity"),
    )

    pronouns = models.CharField(
        max_length=MAX_PRONOUNS_LENGTH,
        blank=True,
        help_text=_("Preferred pronouns (e.g., he/him, she/her, they/them)"),
    )

    pretalx_id = models.CharField(
        max_length=MAX_PRETALX_ID_LENGTH,
        help_text=_("Unique identifier for the speaker in the Pretalx system"),
    )

    # Empty only for speakers added by hand without one, and those who had no talk when the profiles
    # were split by event.
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="speakers",
        help_text=_("The event this profile is for"),
    )

    # Optional link to a portal account so the speaker can post official Q&A answers on their own
    # talks without being granted event-wide moderation rights.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="speaker_profiles",
        help_text=_(
            "Portal user linked to this speaker "
            "(allows posting official Q&A answers on their talks)"
        ),
    )

    # Set for profiles that belong to the same human being, see ``Person``. Only ``talks.people``
    # writes it, so that no person is left with a single profile or none.
    person = models.ForeignKey(
        Person,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="profiles",
    )

    talks: RelatedManager[Talk]

    class Meta:
        """Metadata for the Speaker model."""

        verbose_name = _("Speaker")
        verbose_name_plural = _("Speakers")
        ordering: ClassVar[list[str]] = ["name"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["event", "pretalx_id"], name="uniq_speaker_event_pretalx_id"
            ),
        ]

    def __str__(self) -> str:
        """Return the speaker name."""
        return self.name

    @property
    def has_current_photo(self) -> bool:
        """Return True if our copy shows the picture that ``avatar`` points to."""
        return bool(self.avatar and self.photo and self.photo_source == self.avatar)

    @property
    def photo_url(self) -> str:
        """Return the address of our copy, else the one on Pretalx, else an empty string."""
        return self.photo.url if self.has_current_photo else self.avatar


def _talk_image_upload_path(instance: Talk, filename: str) -> str:
    """Return the upload path for a talk image, using the event's assets sub-directory."""
    # Guard on event_id (no query, no RelatedObjectDoesNotExist): Talk.event is required,
    # so its accessor raises when unset, which can happen for an unsaved talk mid-creation.
    subdir = instance.event.slug if instance.event_id else ""
    if subdir:
        return f"talk_images/{subdir}/{filename}"
    return f"talk_images/{filename}"


def _is_open_to(user: AbstractBaseUser | AnonymousUser | None, event: Event | None) -> bool:
    """Return whether *event* is active and either public or one *user* holds a ticket for."""
    if event is None or not event.is_active:
        return False
    if event.visibility == event.Visibility.PUBLIC:
        return True
    if user is None or not user.is_authenticated:
        return False
    member_events = getattr(user, "events", None)
    return member_events is not None and member_events.filter(pk=event.pk).exists()


def user_can_watch_videos(
    user: AbstractBaseUser | AnonymousUser | None,
    event: Event | None,
) -> bool:
    """
    Return whether *user* may watch recordings belonging to *event*.

    Superusers always may. Everyone else needs the event to be active first: deactivating an event
    takes it off the site for everyone, so there is nothing left to play. Given an active event,
    ticket holders may, and everyone else only once it is public. A schedule-only event publishes
    its programme but keeps the recordings for ticket holders.

    Kept separate from ``TalkQuerySet.accessible_to``, which decides whether a talk is *listed*. A
    schedule-only talk is listed to everyone and playable only by members.
    """
    if getattr(user, "is_superuser", False):
        return True
    return _is_open_to(user, event)


def user_can_join_qa(
    user: AbstractBaseUser | AnonymousUser | None,
    event: Event | None,
) -> bool:
    """
    Return whether *user* may post or vote in *event*'s Q&A.

    Reading the thread only needs the talk to be listed, but taking part needs a relationship with
    the event: a ticket, or an event that is public and therefore open to anyone. Without that,
    holding a ticket for last year's public archive was enough to post into the Q&A of the
    conference running right now, which is the one place moderator attention is scarcest.

    The event's team always may: its moderators run the Q&A, and its volunteers and talk editors
    may have no ticket.
    """
    if is_qa_moderator(user, event):
        return True
    if event is not None and event.is_active and event.pk in getattr(user, "team_event_ids", ()):
        return True
    # Registration is open on a public event, so requiring a ticket there would only mean "whoever
    # happened to register through this event", which protects nothing.
    return _is_open_to(user, event)


def user_can_rate(user: AbstractBaseUser | AnonymousUser | None, talk: Talk) -> bool:
    """
    Return whether *user* may rate *talk*.

    A rating is about a talk the person saw, so the talk must have started. A talk that has not yet
    started (including an unscheduled one, parked at ``FAR_FUTURE``) cannot have been seen. Taking
    part also needs the same relationship with the event as the Q&A: a ticket, or an event open to
    anyone. A login is always needed, because the one-rating-per-person rule is per account.
    """
    if not getattr(user, "is_authenticated", False):
        return False
    if talk.start_time > timezone.now():
        return False
    return user_can_join_qa(user, talk.event)


def user_can_edit_talk(user: AbstractBaseUser | AnonymousUser | None, talk: Talk) -> bool:
    """
    Return whether *user* may change *talk* on the admin site.

    True for a talk editor of its event, and for staff with Django's own permission. ``TalkAdmin``
    decides again when the page opens; this is for offering the link.
    """
    if not getattr(user, "is_active", False):
        return False
    if talk.event_id in getattr(user, "edited_event_ids", ()):
        return True
    has_perm = getattr(user, "has_perm", None)
    return bool(getattr(user, "is_staff", False) and has_perm and has_perm("talks.change_talk"))


def is_qa_moderator(
    user: AbstractBaseUser | AnonymousUser | None,
    event: Event | None,
) -> bool:
    """
    Return whether *user* moderates the Q&A of *event*.

    Superusers moderate every event. Anyone else moderates only the events listed in their
    ``moderated_events``, so a person can moderate one conference and be an attendee at another.
    Staff status (``is_staff``) plays no part: it opens the admin site, which is a different thing
    from running one event, and treating it as moderation everywhere is what made volunteers a
    property of the account instead of the event.

    *event* is required so that no caller can forget to scope the check. Pass ``None`` only where
    there truly is no event in play: the answer is then about site-wide moderators alone, and
    everyone else gets ``False``.

    Lives here rather than in ``talks.views_qa`` so the access predicates above can use it without
    importing from the view layer. ``views_qa.is_moderator`` is the same check and stays as the name
    the views and templates already use.
    """
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if event is None:
        return False
    # ``moderated_event_ids`` only exists on CustomUser. Anything else (an alternative auth backend,
    # a test double) simply moderates nothing.
    return event.pk in getattr(user, "moderated_event_ids", ())


def can_answer_officially(
    user: AbstractBaseUser | AnonymousUser | None,
    talk: Talk,
) -> bool:
    """
    Return whether *user* may post an official Q&A answer on *talk*.

    Event moderators always can. A speaker linked to *talk* via ``Speaker.user`` can also answer
    questions on their own talk without gaining moderation rights over the event.
    """
    if is_qa_moderator(user, talk.event):
        return True
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return talk.speakers.filter(user_id=user.pk).exists()


def unlock_video_access(
    talks: list[Talk],
    user: AbstractBaseUser | AnonymousUser | None,
) -> None:
    """
    Decide video access for a list of talks using at most one membership query.

    Calling ``user_can_watch_videos`` per row would issue a membership query per row, so the
    viewer's events are fetched once and the decision is made once per event.

    Reads ``talk.event`` for the visibility, so callers should ``select_related("event")``.
    """
    if not talks:
        return

    if getattr(user, "is_superuser", False):
        for talk in talks:
            talk.videos_unlocked = True
        return

    member_event_ids: set[int] = set()
    if user is not None and user.is_authenticated:
        member_events = getattr(user, "events", None)
        if member_events is not None:
            member_event_ids = set(member_events.values_list("pk", flat=True))

    decided: dict[int, bool] = {}
    for talk in talks:
        event_id = talk.event_id
        if event_id not in decided:
            # Same rule as ``user_can_watch_videos``, batched: an active event, then either
            # membership or public visibility.
            decided[event_id] = talk.event.is_active and (
                event_id in member_event_ids or talk.event.visibility == Event.Visibility.PUBLIC
            )
        talk.videos_unlocked = decided[event_id]


class TalkQuerySet(models.QuerySet["Talk"]):  # type: ignore[call-arg]
    """Custom queryset for ``Talk`` with access-control helpers."""

    def scheduled(self) -> Self:
        """
        Exclude talks that have no real slot yet (left at the ``FAR_FUTURE`` sentinel start time).

        Keeps the sentinel knowledge next to ``FAR_FUTURE`` instead of repeating the
        ``exclude(start_time=FAR_FUTURE)`` lookup across the schedule/chair views.
        """
        return self.exclude(start_time=FAR_FUTURE)

    def accessible_to(self, user: AbstractBaseUser | AnonymousUser | None) -> Self:
        """
        Return talks the given user is allowed to see listed.

        Superusers see every talk. Everyone else sees talks on *active* events only, and within
        those the union of two sets: events they are a member of, and events that are not hidden. A
        logged-in visitor browsing an event they hold no ticket for therefore sees exactly what an
        anonymous visitor sees, plus their own events.

        Anonymous users have no ``events`` relation, so membership is skipped rather than
        dereferenced. ``None`` is treated as anonymous. Every talk belongs to an event
        (``Talk.event`` is required), so there is no event-less escape hatch.

        ``hide`` takes a talk out of every non-superuser view whatever its event's visibility, so an
        embargoed session can be held back even on an otherwise public event.

        ``is_active`` binds both halves, membership included. Deactivating an event is how an
        organizer takes it off the site, and ``events_visible_to`` / ``visible_events`` already drop
        inactive events from the event picker, so anything still reachable here would only be
        reachable by direct URL: visible to whoever kept a link, invisible to everyone navigating
        normally. Holding a ticket does not change that: the event is gone.

        This decides *listing* only. Whether the recording can be played is a separate question: a
        schedule-only event lists its talks to everyone but withholds the video.
        """
        if getattr(user, "is_superuser", False):
            return self

        visible = Q(event__visibility__in=PUBLICLY_LISTED_VISIBILITIES)
        if user is not None and user.is_authenticated:
            # Includes the events they have a right at: a moderator of a hidden event needs its
            # talks even without a membership. ``visible_events`` offers the same events. Only
            # CustomUser has the method; anything else (an alternative auth backend, a test double)
            # gets the public set instead of an error.
            own_events_q = getattr(user, "own_events_q", None)
            if own_events_q is not None:
                visible |= own_events_q("event")

        return self.filter(visible, event__is_active=True).exclude(hide=True)

    def with_streamings(self) -> list[Talk]:
        """
        Evaluate the queryset and batch-load the ``streaming`` cache on every row.

        Returns a list (not a queryset): like Django's own ``prefetch_related`` chain, this is a
        terminal operation, because further filtering would invalidate the cache. Use it in views
        where you would otherwise call ``list(qs)`` and then iterate each talk's ``get_video_link``
        / ``get_transcription_url`` / ``streaming``.
        """
        talks = list(self)
        prefetch_streamings(talks)
        return talks

    def with_video_access(
        self,
        user: AbstractBaseUser | AnonymousUser | None,
    ) -> list[Talk]:
        """
        Evaluate the queryset, batch-load streamings, and resolve the video gate on every row.

        Terminal like ``with_streamings``. Use it wherever a template will call ``get_video_link``
        or ``get_transcription_url``, or those will return "" for everyone.
        """
        talks = self.with_streamings()
        unlock_video_access(talks, user)
        return talks

    def with_rating_stats(self) -> Self:
        """
        Annotate each talk with ``average_rating`` and ``rating_count``.

        Centralizes the per-row aggregate used by the talk list, upcoming-talks partial, and admin
        so the annotation lives in one place and templates can rely on the same attribute names
        everywhere.

        ``Count`` uses ``distinct=True`` because callers chain this after a search that may join
        ``speakers`` (the author/all scope adds ``Q(speakers__name__icontains=...)``). That join
        fans each talk row out once per speaker, and a plain ``Count("ratings")`` would then count
        every rating once per speaker, inflating the displayed total. ``Avg`` needs no ``distinct``:
        the fan-out duplicates every rating uniformly, so the average is unaffected (and
        ``distinct`` would wrongly collapse equal scores).
        """
        return self.annotate(
            average_rating=Avg("ratings__score"),
            rating_count=Count("ratings", distinct=True),
        )


def pretalx_code_from_link(link: str) -> str:
    """
    Return the Pretalx submission code in *link*, or "" when *link* is not a Pretalx talk page.

    Pretalx talk pages live at ``<event url>/talk/<CODE>``, so the code is the last path segment and
    only counts when the segment before it is ``talk``. A query string, a fragment and a trailing
    slash are ignored. Any other link, such as a schedule page that several hand-made talks share,
    has no code, so it can never make two different talks look like copies of one submission.
    """
    try:
        path = urlparse(link).path.rstrip("/")
    except ValueError:
        return ""
    segments = path.split("/")
    if len(segments) < 2 or segments[-2] != "talk":  # noqa: PLR2004 (code plus its "talk")
        return ""
    code = segments[-1]
    if not _PRETALX_CODE.fullmatch(code) or len(code) > MAX_PRETALX_CODE_LENGTH:
        return ""
    return code


class Talk(models.Model):
    """Represents a conference talk."""

    class PresentationType(models.TextChoices):
        """Enumeration of presentation types."""

        KEYNOTE = "Keynote", _("Keynote")
        KIDS = "Kids", _("Kids")
        LIGHTNING = "Lightning", _("Lightning Talk")
        OPEN = "Open Space", _("Open Space")
        PANEL = "Panel", _("Panel")
        PLENARY = "Plenary", _("Plenary")
        TALK = "Talk", _("Talk")
        TUTORIAL = "Tutorial", _("Tutorial")

    DEFAULT_DURATIONS: ClassVar[dict[str, timedelta]] = {
        PresentationType.KEYNOTE: timedelta(minutes=45),
        PresentationType.KIDS: timedelta(minutes=30),
        PresentationType.PANEL: timedelta(minutes=45),
        PresentationType.TALK: timedelta(minutes=30),
        PresentationType.TUTORIAL: timedelta(minutes=45),
    }

    presentation_type = models.CharField(
        max_length=10,
        choices=PresentationType.choices,
        default=PresentationType.TALK,
        help_text=_("Type of the presentation"),
    )
    title = models.CharField(
        max_length=MAX_TALK_TITLE_LENGTH,
        help_text=_("Title of the talk"),
    )
    speakers: models.ManyToManyField[Speaker, Speaker] = models.ManyToManyField(
        Speaker,
        related_name="talks",
        help_text=_("Speakers giving this talk"),
    )
    abstract = models.TextField(
        blank=True,
        help_text=_("Talk abstract"),
    )
    description = models.TextField(
        blank=True,
        help_text=_("Full description of the talk"),
    )
    start_time = models.DateTimeField(
        blank=True,
        default=FAR_FUTURE,
        help_text=_("Date and time when the talk is scheduled"),
    )
    duration = models.DurationField(
        blank=True,
        default=timedelta(),
        help_text=_("Duration of the talk"),
    )
    # Derived as ``start_time + duration``. Set by apply_derived_defaults() before every
    # save so it stays in sync. Stored as a regular column so it is indexable.
    end_time = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Computed talk end time (start_time + duration). Never set directly."),
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="talks",
        help_text=_("Room where the talk takes place"),
    )
    track = models.CharField(
        max_length=MAX_TRACK_NAME_LENGTH,
        blank=True,
        default=EMPTY_TRACK_NAME,
        help_text=_("Track or category of the talk"),
    )
    external_image_url = models.URLField(
        max_length=MAX_IMAGE_URL_LENGTH,
        blank=True,
        default="",
        help_text=_("URL to an externally hosted image"),
    )
    image = models.ImageField(
        upload_to=_talk_image_upload_path,
        # The path holds the event's slug, up to 100 characters, and the name of a generated card.
        max_length=255,
        blank=True,
        null=True,
        help_text=_("Image for the talk. Overrides the external image URL if provided."),
    )
    image_locked = models.BooleanField(
        default=False,
        help_text=_(
            "Keep this image: the Pretalx import never replaces it with a generated card. Set "
            "automatically when an image is uploaded here."
        ),
    )
    pretalx_link = models.URLField(
        blank=True,
        default="",
        help_text=_("Link to talk description in pretalx"),
    )
    # Stored rather than parsed on demand so lookups can use an index and the database can refuse
    # a second talk with the same code in one event (see Meta.constraints). save() fills it in.
    pretalx_code = models.CharField(
        max_length=MAX_PRETALX_CODE_LENGTH,
        blank=True,
        default="",
        editable=False,
        help_text=_("Pretalx submission code, taken from the Pretalx link when the talk is saved."),
    )
    slido_link = models.URLField(
        blank=True,
        default="",
        help_text=_(
            "Link to questions on Slido. Overrides the room's link if provided. Whoever may see "
            "the talk sees it, also without a login.",
        ),
    )
    video_link = models.URLField(
        validators=[validate_video_link],
        blank=True,
        default="",
        help_text=_("Link to talk recording. Overrides the calculated streaming link if provided."),
    )
    transcription_url = models.URLField(
        blank=True,
        default="",
        help_text=_("Link to external transcription page for this talk."),
    )
    video_start_time = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text=_("Start time in seconds"),
    )
    # Required: every talk belongs to an event (migration 0028 backfills existing rows,
    # 0029 tightens to NOT NULL). on_delete=CASCADE: deleting an event removes its talks.
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.CASCADE,
        related_name="talks",
        help_text=_("Event this talk belongs to"),
    )
    # Deprecated and no longer read or written: staff roles live in ``staffing.Assignment`` now,
    # and staffing migration 0002 copied every chair there. The column stays for one release so a
    # rollback still finds its data. Drop it afterwards.
    session_chair = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="chaired_talks",
        null=True,
        blank=True,
        help_text=_("User who volunteered to chair this session"),
    )
    hide = models.BooleanField(
        default=False,
        help_text=_(
            "Hide this talk from everyone except administrators, whatever the event's "
            "visibility and even for ticket holders. Use it for an embargoed or cancelled "
            "session.",
        ),
    )
    created_at = models.DateTimeField(
        default=timezone.now,
        help_text=_("When this talk was added to the system"),
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text=_("When this talk was last modified"),
    )

    ratings: RelatedManager[Rating]

    # Whether the current viewer may be shown this talk's recording. Set per request by the
    # view layer, through ``unlock_video_access`` or ``allow_videos_for``. It defaults to False
    # so the gate fails closed: a view that forgets to set it renders no player, which is an
    # obvious bug, rather than leaking a recording, which is a silent one.
    videos_unlocked: bool = False

    # Whether the current viewer may see this talk's rating summary. Set per request by views
    # that list talks of several events at once. Defaults to False for the same reason as above.
    show_rating_summary: bool = False

    objects: ClassVar[TalkQuerySet] = TalkQuerySet.as_manager()  # type: ignore[assignment]

    class Meta:
        """Metadata options for the Talk model."""

        ordering: ClassVar[list[str]] = ["start_time"]
        verbose_name = _("Talk")
        verbose_name_plural = _("Talks")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            # Two overlapping imports each created a talk they saw as missing. Codes are compared
            # case-insensitively, like every lookup does. Upper comes first so the index also serves
            # lookups by code alone (the admin search, the talk URL).
            models.UniqueConstraint(
                Upper("pretalx_code"),
                "event",
                condition=~Q(pretalx_code=""),
                name="unique_pretalx_code_per_event",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["start_time"]),
            models.Index(fields=["room"]),
            models.Index(fields=["event"]),
            # Composite indexes for common query patterns
            models.Index(fields=["room", "start_time"]),
            models.Index(fields=["hide", "start_time"]),
            models.Index(fields=["presentation_type", "start_time"]),
            models.Index(fields=["event", "start_time"]),
            # Speeds up the "current"/"completed" status filter and Streaming overlap checks.
            models.Index(fields=["end_time"]),
            models.Index(fields=["room", "end_time"]),
        ]

    def __str__(self) -> str:
        """Return a string representation of the talk."""
        return f"{self.title} by {self.speaker_names}"

    # Columns ``apply_derived_defaults`` computes rather than reads. Named here so ``save`` can keep
    # them in a partial write; see the note there.
    DERIVED_FIELDS: ClassVar[tuple[str, ...]] = (
        "duration",
        "track",
        "end_time",
        "video_link",
        "pretalx_code",
    )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """
        Save the talk, filling in derived field defaults first.

        A partial save has to carry the derived columns too. ``apply_derived_defaults`` recomputes
        ``end_time`` from ``start_time + duration``, but an ``update_fields`` naming only
        ``start_time`` writes just that column, so the recomputed value was assigned to the instance
        and then dropped. The Pretalx importer saves exactly that way, so a talk moved to a new slot
        kept its old end time in the database: the detail page printed the wrong finish, the
        "Happening Now" and "Completed" filters both key on ``end_time``, and so does the room
        overlap check.

        Only the derived columns that the recomputation actually changed are added. Adding all of
        them would let any partial save write back whatever this instance held when it was loaded,
        so a session chair toggled on a copy loaded before an admin pasted a recording link would
        quietly put the old link back. An unchanged value was either already in the database or was
        set by the caller, who then chose not to name it.

        An empty ``update_fields`` is left alone: Django treats that as "skip the save entirely",
        and turning that into a write would be a surprise of its own.
        """
        before = {field: getattr(self, field) for field in self.DERIVED_FIELDS}
        self.apply_derived_defaults()
        update_fields = kwargs.get("update_fields")
        if update_fields:
            recomputed = {f for f in self.DERIVED_FIELDS if getattr(self, f) != before[f]}
            kwargs["update_fields"] = {*update_fields, *recomputed}
        super().save(*args, **kwargs)

    def apply_derived_defaults(self) -> None:
        """
        Populate fields that are derived from other data before persisting.

        Kept separate from ``save()`` so the defaulting rules can be unit tested without a database
        round-trip and reused by importers that build talks in bulk.
        """
        if not self.duration:
            self.duration = self.default_duration()
        if not self.track:
            self.track = self.default_track()
        # The admin form stores None when the start time is cleared, which means "no slot yet".
        self.start_time = self.start_time or FAR_FUTURE
        self.end_time = self.start_time + self.duration
        self.video_link = self._enrich_video_link()
        self.pretalx_code = pretalx_code_from_link(self.pretalx_link)

    def default_duration(self) -> timedelta:
        """Return the default duration for this talk's presentation type."""
        return self.DEFAULT_DURATIONS.get(self.presentation_type, timedelta())

    def default_track(self) -> str:
        """Return the default track name for this talk's presentation type."""
        return self.default_track_for(self.presentation_type)

    @classmethod
    def default_track_for(cls, presentation_type: str) -> str:
        """
        Return the track ``save()`` fills in for a talk of *presentation_type* that has none.

        The importer needs this before it has a saved talk: comparing an empty Pretalx track with
        the stored default would otherwise report a change on every run.
        """
        if presentation_type == cls.PresentationType.LIGHTNING:
            return LIGHTNING_TRACK_NAME
        return EMPTY_TRACK_NAME

    def clean(self) -> None:
        """Validate the Pretalx code, room/event coherence, and that the talk doesn't overlap."""
        super().clean()
        self._validate_unique_pretalx_code()
        self.start_time = self.start_time or FAR_FUTURE

        # A talk's room must belong to the same event as the talk (rooms are event-scoped).
        # Guarded on event_id so it stays correct while a talk is mid-edit without an event.
        if self.room is not None and self.event_id and self.room.event_id != self.event_id:
            raise ValidationError(
                _("The selected room belongs to a different event than this talk."),
            )

        # Talks without a slot all sit at the same sentinel time, which is not a real overlap.
        if not self.room or not self.is_scheduled or not self.duration:
            return

        if self.has_room_conflict(
            self.room,
            self.start_time,
            self.duration,
            exclude_pk=self.pk,
        ):
            raise ValidationError(
                _("This talk overlaps with another talk in the same room."),
            )

    def _validate_unique_pretalx_code(self) -> None:
        """
        Refuse a Pretalx link whose code another talk in the same event already has.

        The ``unique_pretalx_code_per_event`` constraint guards the database, but a form that leaves
        out ``pretalx_code`` (the admin's, as the field is not editable) makes Django skip every
        constraint naming it. A duplicate then reached the database as an IntegrityError, a 500.
        """
        self.pretalx_code = pretalx_code_from_link(self.pretalx_link)
        if not self.pretalx_code or not self.event_id:
            return
        duplicate = (
            Talk.objects.filter(event_id=self.event_id, pretalx_code__iexact=self.pretalx_code)
            .exclude(pk=self.pk)
            .exists()
        )
        if duplicate:
            raise ValidationError(
                {"pretalx_link": _("Another talk in this event already has this Pretalx link.")},
            )

    @classmethod
    def has_room_conflict(
        cls,
        room: Room,
        start_time: datetime,
        duration: timedelta,
        *,
        exclude_pk: int | None = None,
    ) -> bool:
        """
        Return True if a talk in ``room`` overlaps the proposed time window.

        Two talks overlap when one starts before the other ends **and** ends after the other starts.
        The check is performed against persisted ``Talk`` rows so it is safe to call before
        ``save()``.
        """
        if not room or not start_time or not duration:
            return False

        end_time = start_time + duration
        qs = cls.objects.filter(
            room=room,
            start_time__lt=end_time,
            end_time__gt=start_time,
        )
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        return qs.exists()

    def _enrich_video_link(self) -> str:
        """
        Add provider-specific query parameters to the video link.

        Only operates on ``self.video_link`` (the stored field), not on streaming fallback URLs. The
        method is idempotent: the parameter is only added when it is not already present.
        """
        if not self.video_link:
            return ""

        if is_youtube_url(self.video_link) and "enablejsapi=1" not in self.video_link.lower():
            return add_query_param(self.video_link, "enablejsapi", "1")
        return self.video_link

    # Allow missing the first minute of the talk
    STREAMING_START_MARGIN: ClassVar[timedelta] = timedelta(minutes=1)

    @cached_property
    def streaming(self) -> Streaming | None:
        """
        Return the streaming covering this talk's slot, or ``None``.

        ``cached_property`` caches the result on the instance, so callers (the admin display,
        ``get_video_link``, ``get_transcription_url``, ``get_video_start_time``) all share one query
        per Talk. For list views, ``TalkQuerySet.with_streamings`` pre-populates the cache in a
        single batch query to avoid N+1.
        """
        if not self.room or not self.start_time:
            return None
        # At least half of the talk must be covered by the streaming
        min_duration = self.duration / 2
        return Streaming.objects.filter(
            room=self.room,
            start_time__lte=self.start_time + self.STREAMING_START_MARGIN,
            end_time__gte=self.start_time + min_duration,
        ).first()

    def get_streaming(self) -> Streaming | None:
        """Compatibility alias for ``self.streaming``; prefer the property in new code."""
        return self.streaming

    def get_video_start_time(self) -> int:
        """
        Return the video start time for this talk.

        Returns the talk's stored video_start_time if it exists. Otherwise, calculates the start
        time based on the corresponding streaming. Returns 0 if no start time can be determined, or
        if the talk has its own recording: that one starts with the talk, not with the room stream.
        """
        if self.video_start_time is not None:
            return self.video_start_time

        # Calculate seconds between streaming start and talk start
        if (streaming := self.streaming) and self._plays(streaming):
            # A stream may start up to STREAMING_START_MARGIN after the talk, which would give a
            # negative offset ("Jump to -0:30"). The talk is then at the very start of the video.
            return max(0, int((self.start_time - streaming.start_time).total_seconds()))
        return 0

    def _plays(self, streaming: Streaming) -> bool:
        """Return whether the talk's video is the room stream, also when the link was copied."""
        link = streaming.video_link
        # ``save`` adds the player parameter to the talk's link, not to the stream's.
        return self.video_link in ("", link, add_query_param(link, "enablejsapi", "1"))

    def allow_videos_for(self, user: AbstractBaseUser | AnonymousUser | None) -> Self:
        """
        Resolve and cache whether *user* may watch this talk's recording.

        Returns self.
        """
        self.videos_unlocked = user_can_watch_videos(user, self.event)
        return self

    def has_recording(self) -> bool:
        """
        Return whether a recording exists, ignoring who is asking.

        For callers that report on the catalogue rather than render a player: the dashboard counter
        and the admin column. Those must not change per viewer, so they cannot go through
        ``get_video_link``.
        """
        if self._upcoming_and_links_hidden():
            return False
        return bool(self.video_link or (self.streaming and self.streaming.video_link))

    def _upcoming_and_links_hidden(self) -> bool:
        """Return whether this talk is still upcoming and upcoming links are not shown."""
        return self.get_timing() == self.TalkTiming.UPCOMING and not getattr(
            settings,
            "SHOW_UPCOMING_TALKS_LINKS",
            False,
        )

    def get_video_link(self) -> str:
        """
        Return the Video link for this talk, or "" when the viewer may not watch it.

        Returns the talk's own video_link if it exists. Otherwise, finds the appropriate streaming
        for this talk and returns its link with the correct timestamp. Returns an empty string if no
        link is found or if the talk is in the future.

        Also returns "" unless the view layer has unlocked videos for the current viewer via
        ``allow_videos_for`` or ``unlock_video_access``. Templates render this straight into an
        iframe src, so withholding the URL is what withholds the recording. Callers that want the
        link regardless of any viewer should use ``has_recording`` or read ``video_link``.

        Whatever form a YouTube link is stored in, what comes out is the embeddable one. A
        ``youtu.be`` or ``watch?v=`` URL is served with ``X-Frame-Options: SAMEORIGIN`` and shows an
        empty box inside the player, so the conversion happens here rather than at save time:
        organizers keep pasting short links, and rows already holding one are fixed on read.
        """
        if not self.videos_unlocked:
            return ""

        # Optionally hide upcoming talks
        if self._upcoming_and_links_hidden():
            return ""

        if self.video_link:
            return embeddable_video_url(self.video_link)

        streaming = self.streaming
        if streaming:
            return embeddable_video_url(streaming.video_link)

        return ""

    @cached_property
    def video_provider(self) -> str:
        """
        Return the canonical video provider name for the talk's video link.

        Returns "Youtube" for youtube.com, youtu.be and youtube-nocookie.com links, "Vimeo" for
        vimeo.com links (subdomains included), and an empty string for anything else. The host is
        parsed, so a URL that only mentions a provider in its path is not taken for one.

        Reads the stored link, and the covering streaming's as a fallback, rather than going through
        ``get_video_link``. Who hosts a recording does not depend on who is asking, and routing
        through the viewer gate made this ``cached_property`` cache an answer that was only true for
        one viewer: read it before the view calls ``allow_videos_for`` and the cached "" stayed, so
        the player would render without its provider-specific controls. Templates pair it with
        ``get_video_link`` anyway, which is what actually withholds a recording.
        """
        video_link = self.video_link or (self.streaming.video_link if self.streaming else "")
        # Every YouTube host (youtu.be included) gives the same name, so templates only need to
        # check for "Youtube".
        if is_youtube_url(video_link):
            return VideoProvider.Youtube.name
        if is_vimeo_url(video_link):
            return VideoProvider.Vimeo.name
        return ""

    @cached_property
    def speaker_names(self) -> str:
        """
        Return a formatted list of speaker names.

        - 1 speaker: "Jane Smith"
        - 2 speakers: "Jane Smith & John Doe"
        - 3 speakers: "Jane Smith, John Doe & Julio Batista"
        - 4 or more: "Jane Smith, John Doe & 3 more"

        Cached after first access. Callers should use prefetch_related("speakers") on the queryset
        to avoid N+1 queries in list views.

        ``self.speakers.all()`` reuses the ``prefetch_related`` cache when present, but a
        ``.values_list("name")`` chained on it would issue a fresh query that ignores the cache, so
        iterate the prefetched objects directly.
        """
        speakers_list: list[str] = [s.name for s in self.speakers.all()]

        match speakers_list:
            case [single_name]:
                return single_name
            case [first, second]:
                return f"{first} & {second}"
            case [first, second, third]:
                return f"{first}, {second} & {third}"
            case [first, second, *others]:
                return f"{first}, {second} & {len(others)} more"
            case _:
                return ""

    class TalkTiming(IntEnum):
        """
        Represents a talk's timing relative to now.

        - PAST (-1): Talk has ended
        - CURRENT (0): Talk is happening now (or very soon)
        - UPCOMING (1): Talk will happen in the future
        """

        PAST = -1
        CURRENT = 0
        UPCOMING = 1

    def get_timing(self) -> TalkTiming:
        """Return if the talk is in the past, present or future."""
        now = timezone.now()
        margin = TIMING_MARGIN
        end_time = self.start_time + self.duration

        if end_time + margin < now:
            return self.TalkTiming.PAST

        if self.start_time - margin > now:
            return self.TalkTiming.UPCOMING

        return self.TalkTiming.CURRENT

    @property
    def is_scheduled(self) -> bool:
        """
        Return False when the talk still carries the ``FAR_FUTURE`` unscheduled sentinel.

        Compares the instant, as ``TalkQuerySet.scheduled`` does: every writer (the field default,
        the Pretalx import) stores exactly ``FAR_FUTURE``. The year of an aware datetime depends on
        its time zone, so the old year check misread the sentinel converted to a zone west of UTC
        (31 December 2049 there) as a real slot.
        """
        return self.start_time != FAR_FUTURE

    def is_upcoming(self) -> bool:
        """
        Check if the talk is upcoming.

        Returns True if the talk has a real future slot, otherwise False.
        """
        return self.is_scheduled and self.get_timing() == self.TalkTiming.UPCOMING

    def is_current(self) -> bool:
        """Return True if the talk is currently happening (within the timing margin)."""
        return self.is_scheduled and self.get_timing() == self.TalkTiming.CURRENT

    def can_be_attended(self) -> bool:
        """Return True while a visitor can still plan to attend: it has a slot and is not over."""
        return self.is_scheduled and self.get_timing() != self.TalkTiming.PAST

    def has_active_streaming(self) -> bool:
        """
        Check if the streaming associated with this talk is still ongoing.

        - True: the video is in a live streaming.
        - False: the talk was not streamed or the video is a recording.
        """
        streaming = self.streaming
        return bool(streaming and streaming.is_active())

    def get_image_url(self) -> str:
        """
        Return the image URL, or an empty string when no image is available.

        Prefer the uploaded talk image, then the external image URL, then the event's uploaded
        ``default_talk_image``, and finally fall back to ``talk_images/<slug>/default.jpg`` (or
        ``talk_images/default.jpg``) only if that file exists in default storage.
        """
        if self.image:
            return self.image.url
        if self.external_image_url:
            return self.external_image_url
        if self.event and self.event.default_talk_image:
            return str(self.event.default_talk_image.url)
        candidates: list[str] = []
        if self.event:
            candidates.append(f"talk_images/{self.event.slug}/default.jpg")
        candidates.append("talk_images/default.jpg")
        for rel_path in candidates:
            if default_storage.exists(rel_path):
                return default_storage.url(rel_path)
        return ""

    def get_slido_link(self) -> str:
        """
        Return the Slido link for this talk.

        Returns the talk's own slido_link if it exists, otherwise falls back to the room's
        slido_link. Returns an empty string if neither exists.
        """
        if self.slido_link:
            return self.slido_link

        if self.room and self.room.slido_link:
            return self.room.slido_link

        return ""

    def get_transcription_url(self) -> str:
        """
        Return the transcription URL for this talk, or "" when the viewer may not read it.

        Returns the talk's own transcription_url if set. Otherwise falls back to the
        transcription_url from the matched streaming session for this talk's room and time slot.
        Returns an empty string if neither source provides a URL.

        Gated on the same flag as ``get_video_link``: a transcription is the recording in text form,
        so publishing it on a schedule-only event would hand over the content the video gate is
        there to withhold. For the same reason it also follows ``SHOW_UPCOMING_TALKS_LINKS``.
        """
        if not self.videos_unlocked or self._upcoming_and_links_hidden():
            return ""

        if self.transcription_url:
            return self.transcription_url

        streaming = self.streaming
        if streaming and streaming.transcription_url:
            return streaming.transcription_url

        return ""

    def get_rating_stats(self) -> RatingStats:
        """
        Return the aggregate rating statistics for this talk in a single query.

        ``average`` is ``None`` when no ratings exist (matching Django's ``Avg`` semantics); callers
        that want a numeric fallback should coalesce explicitly.
        """
        stats = self.ratings.aggregate(average=Avg("score"), total=Count("id"))
        return RatingStats(average=stats["average"], total=stats["total"])


def _match_streaming(talk: Talk, candidates: list[Streaming]) -> Streaming | None:
    """Return the first streaming in ``candidates`` that covers ``talk``'s slot."""
    if not talk.start_time:
        return None
    window_start = talk.start_time + Talk.STREAMING_START_MARGIN
    min_end = talk.start_time + (talk.duration / 2)
    for s in candidates:
        if s.start_time <= window_start and s.end_time >= min_end:
            return s
    return None


def prefetch_streamings(talks: list[Talk]) -> None:
    """
    Batch-load streamings for the given talks and cache them per-instance.

    Each access to ``Talk.streaming`` triggers a query unless the value is already cached on the
    instance; in list views this would be an N+1 (one query per row from ``get_video_link`` /
    ``get_transcription_url`` / ``has_active_streaming``). This helper runs a single ``IN`` query
    for every room involved, matches each talk to its covering streaming in Python, and writes the
    result into the ``streaming`` ``cached_property`` slot so subsequent access is free.

    Prefer ``TalkQuerySet.with_streamings`` in views; this lower-level function is used when you
    already have a list of talks (e.g. after pagination).

    Safe to call with an empty list; idempotent.
    """
    if not talks:
        return

    room_ids = {t.room_id for t in talks if t.room_id is not None}  # type: ignore[attr-defined]
    streamings_by_room: dict[int, list[Streaming]] = {}
    if room_ids:
        # order_by("start_time") so a talk covered by more than one streaming matches the same
        # (earliest) one the ``Talk.streaming`` cached_property would pick via .first(), which
        # honors Streaming.Meta.ordering. Without it the batch path could pick a different row.
        for s in (
            Streaming.objects.filter(room_id__in=room_ids)
            .only(
                "id",
                "room_id",
                "start_time",
                "end_time",
                "video_link",
                "transcription_url",
            )
            .order_by("start_time")
        ):
            streamings_by_room.setdefault(s.room_id, []).append(s)  # type: ignore[attr-defined]

    for t in talks:
        rid: int | None = t.room_id  # type: ignore[attr-defined]
        candidates = streamings_by_room.get(rid, []) if rid is not None else []
        # ``cached_property`` stores its value in the instance dict under the attribute
        # name, so writing here pre-populates the cache; later reads of ``t.streaming``
        # short-circuit without calling the property's loader.
        t.streaming = _match_streaming(t, candidates)


# Rating + SavedTalk models live in talks.models_rating. Import them here so that importing
# talks.models always registers every Talk-related model with Django. Migrations, admin
# autodiscovery, and model_bakery all rely on that side effect.
from talks.models_open_spaces import OpenSpaceSession  # noqa: E402
from talks.models_pretalx import PendingPretalxChange  # noqa: E402
from talks.models_rating import (  # noqa: E402
    COMMENT_MAX_LENGTH,
    MAX_RATING_SCORE,
    MIN_RATING_SCORE,
    NOTE_MAX_LENGTH,
    AttendeeCalendarToken,
    Rating,
    SavedTalk,
    TalkNote,
)


__all__ = [
    "COMMENT_MAX_LENGTH",
    "EMPTY_TRACK_NAME",
    "FAR_FUTURE",
    "LIGHTNING_TRACK_NAME",
    "MAX_IMAGE_URL_LENGTH",
    "MAX_PRETALX_CODE_LENGTH",
    "MAX_PRETALX_ID_LENGTH",
    "MAX_PRONOUNS_LENGTH",
    "MAX_RATING_SCORE",
    "MAX_ROOM_NAME_LENGTH",
    "MAX_SPEAKER_NAME_LENGTH",
    "MAX_TALK_TITLE_LENGTH",
    "MAX_TRACK_NAME_LENGTH",
    "MIN_RATING_SCORE",
    "NOTE_MAX_LENGTH",
    "TIMING_MARGIN",
    "AttendeeCalendarToken",
    "OpenSpaceSession",
    "PendingPretalxChange",
    "Rating",
    "RatingStats",
    "Room",
    "SavedTalk",
    "Speaker",
    "Streaming",
    "Talk",
    "TalkNote",
    "TalkQuerySet",
]
