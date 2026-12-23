"""
Rating and bookmark models for conference talks.

Split out from ``talks.models`` so the Rating/SavedTalk pair (and their constants) live next to each
other. Uses the string reference ``"talks.Talk"`` for the foreign key so there is no import cycle
with ``talks.models``.
"""

import secrets
from typing import TYPE_CHECKING, ClassVar, Final, NamedTuple

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


if TYPE_CHECKING:
    from users.models import CustomUser


# The talk model by name, so that this module does not import it
_TALK_MODEL: Final = "talks.Talk"
# Rating score bounds (inclusive)
MIN_RATING_SCORE = 1
MAX_RATING_SCORE = 5
# Upper bound for the free-text comment attached to a rating
COMMENT_MAX_LENGTH = 2000
# Upper bound for private per-talk attendee notes
NOTE_MAX_LENGTH = 10_000


class Rating(models.Model):
    """Represents a user's rating of a talk, with an optional comment visible only to admins."""

    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        related_name="ratings",
        help_text=_("The talk being rated"),
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ratings",
        help_text=_("The user who submitted the rating"),
    )
    score = models.PositiveSmallIntegerField(
        help_text=_("Rating score from 1 to 5"),
    )
    comment = models.TextField(
        blank=True,
        max_length=COMMENT_MAX_LENGTH,
        help_text=_("Optional comment about the talk (visible only to admins)"),
    )
    created_at = models.DateTimeField(
        default=timezone.now,
        help_text=_("When this rating was created"),
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        help_text=_("When this rating was last modified"),
    )

    class Meta:
        """Metadata for the Rating model."""

        verbose_name = _("Rating")
        verbose_name_plural = _("Ratings")
        ordering: ClassVar[list[str]] = ["-created_at"]
        indexes: ClassVar[list[models.Index]] = [
            # No (talk, user) index here: the unique constraint below already provides one.
            models.Index(fields=["talk", "-created_at"]),
        ]
        constraints: ClassVar[list[models.CheckConstraint | models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["talk", "user"],
                name="unique_user_talk_rating",
            ),
            models.CheckConstraint(
                condition=models.Q(score__gte=MIN_RATING_SCORE, score__lte=MAX_RATING_SCORE),
                name="rating_score_range",
            ),
        ]

    def __str__(self) -> str:
        """Return a string representation of the rating."""
        return f"{self.user} rated {self.talk}: {self.score}/{MAX_RATING_SCORE}"


class SavedMarks(NamedTuple):
    """The ids of the talks a user bookmarked, and of the ones among them they attend."""

    saved: set[int]
    going: set[int]


class SavedTalk(models.Model):
    """
    A talk the user bookmarked, perhaps only to watch the recording later.

    ``going`` says more: they attend it while it runs, in the room or online, or did so. Only those
    talks can clash with each other, so only those are compared for overlaps and put in the user's
    calendar. A mark made before the talk is a plan, so it is no proof that they were there.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="saved_talks",
        help_text=_("The user who saved the talk"),
    )
    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        related_name="saved_by",
        help_text=_("The saved talk"),
    )
    created_at = models.DateTimeField(
        default=timezone.now,
        help_text=_("When this talk was saved"),
    )
    going: models.BooleanField[bool, bool] = models.BooleanField(
        default=False,
        # A rollback runs the previous release on this schema, and that one inserts without it.
        db_default=False,
        help_text=_("Whether the user attends the talk, or attended it"),
    )

    class Meta:
        """Metadata for the SavedTalk model."""

        verbose_name = _("Saved Talk")
        verbose_name_plural = _("Saved Talks")
        ordering: ClassVar[list[str]] = ["-created_at"]
        # No explicit (user, talk) index: the unique constraint below already provides one.
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["user", "talk"],
                name="unique_user_saved_talk",
            ),
        ]

    def __str__(self) -> str:
        """Return a string representation of the saved talk."""
        return f"{self.user} saved {self.talk}"

    @classmethod
    def talk_ids_for(cls, user: CustomUser) -> set[int]:
        """
        Return the set of ``Talk`` primary keys this user has saved.

        Templates use the result for fast ``talk.pk in saved_talk_ids`` membership checks on each
        row of a talk list, which is why a ``set`` (not a queryset) is returned.
        """
        return cls.marks_for(user).saved

    @classmethod
    def marks_for(cls, user: CustomUser) -> SavedMarks:
        """Return which talks this user saved and which they attend, in one query."""
        rows = list(cls.objects.filter(user=user).values_list("talk_id", "going"))
        return SavedMarks(
            saved={talk_id for talk_id, _going in rows},
            going={talk_id for talk_id, going in rows if going},
        )


def _new_attendee_calendar_token() -> str:
    """Generate a high-entropy URL-safe secret for an attendee's subscribed calendar feed."""
    return secrets.token_urlsafe(32)


class AttendeeCalendarToken(models.Model):
    """
    Revocable per-user token backing the signed saved-talks iCalendar subscription feed.

    Calendar clients poll ``webcal://`` / ``https://`` feeds without session cookies, so the URL
    carries a Django-signed payload containing ``user_id`` and this token. Rotating or deleting the
    row invalidates any previously issued subscription link immediately.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="saved_calendar_token",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        default=_new_attendee_calendar_token,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metadata for AttendeeCalendarToken."""

        verbose_name = _("Attendee calendar token")
        verbose_name_plural = _("Attendee calendar tokens")

    def __str__(self) -> str:
        """Return the owning user."""
        return f"Saved-talks calendar token for {self.user}"

    def rotate(self) -> str:
        """Replace the token in place, revoking any previously signed subscription link."""
        self.token = _new_attendee_calendar_token()
        self.save(update_fields=["token", "rotated_at"])
        return self.token


class TalkNote(models.Model):
    """Private per-talk Markdown note owned strictly by one attendee."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="talk_notes",
        help_text=_("Attendee who wrote this private note"),
    )
    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        related_name="notes",
        help_text=_("Talk this private note belongs to"),
    )
    content = models.TextField(
        blank=True,
        max_length=NOTE_MAX_LENGTH,
        help_text=_("Private note content (plain text or Markdown)"),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metadata for TalkNote."""

        verbose_name = _("Talk note")
        verbose_name_plural = _("Talk notes")
        ordering: ClassVar[list[str]] = ["-updated_at"]
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["user", "talk"],
                name="unique_user_talk_note",
            ),
        ]

    def __str__(self) -> str:
        """Return a short label identifying the note owner and talk."""
        return f"Note by {self.user} on {self.talk}"
