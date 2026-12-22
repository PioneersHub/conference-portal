"""
Data model for staffing an event with volunteers.

An event defines its own staff roles. A talk role (session chair, timekeeper, A/V) is needed in the
talks. A shift role (badge check, questions) is needed during the shifts at a station, which is a
place that is not a talk room, such as the reception. Talks and shifts together are the duties of
the event. One ``Assignment`` row fills one slot of one role in one duty with one person.
"""

import secrets
from typing import TYPE_CHECKING, ClassVar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _


if TYPE_CHECKING:
    from events.models import Event


# Models of other apps, named once so the foreign keys below cannot drift apart.
_EVENT_MODEL = "events.Event"
_ROOM_MODEL = "talks.Room"
_TALK_MODEL = "talks.Talk"

MAX_ROLE_NAME_LENGTH = 60
DEFAULT_ROLE_NAME = "Session Chair"
DEFAULT_ROLE_DESCRIPTION = "Introduces the speaker and keeps the session on track."


class StaffRoleManager(models.Manager["StaffRole"]):
    """Manager for ``StaffRole`` with the one helper that seeds a new event."""

    def create_default_for(self, event: Event) -> StaffRole:
        """
        Return the default "Session Chair" role of *event*, creating it if it is missing.

        Shared by the signal for new events and by the tests, so both describe the same role.
        """
        role, _created = self.get_or_create(
            event=event,
            name=DEFAULT_ROLE_NAME,
            defaults={"description": DEFAULT_ROLE_DESCRIPTION},
        )
        return role


class StaffRole(models.Model):
    """A kind of volunteer job that an event wants covered, in its talks or during its shifts."""

    class Scope(models.TextChoices):
        """Where the role is needed."""

        TALKS = "talks", _("Talks")
        SHIFTS = "shifts", _("Shifts at a station")

    class Importance(models.IntegerChoices):
        """How much the allocator cares about filling this role, as a percentage of normal."""

        NICE_TO_HAVE = 50, _("Nice to have")
        NORMAL = 100, _("Normal")
        ESSENTIAL = 200, _("Essential")

    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_roles",
        help_text=_("Event this role belongs to"),
    )
    name = models.CharField(
        max_length=MAX_ROLE_NAME_LENGTH,
        help_text=_("Short name shown on the staffing grid, for example 'Session Chair'"),
    )
    description = models.TextField(
        blank=True,
        help_text=_("What the volunteer does in this role. Shown to volunteers."),
    )
    scope = models.CharField(
        max_length=10,
        choices=Scope.choices,
        default=Scope.TALKS,
        help_text=_(
            "Talks: needed in the talks, such as a session chair. Shifts: needed at a station, "
            "such as the reception, during the shifts you create there.",
        ),
    )
    default_slots = models.PositiveSmallIntegerField(
        default=1,
        help_text=_(
            "For a talk role: how many people each talk needs in this role. Use 0 for a role "
            "that only some talks need, and set the number on those talks. A shift role ignores "
            "this: each shift states its own numbers.",
        ),
    )
    importance = models.PositiveSmallIntegerField(
        choices=Importance.choices,
        default=Importance.NORMAL,
        help_text=_(
            "When there are not enough volunteers, the automatic allocation fills the more "
            "important roles first.",
        ),
    )
    combinable = models.BooleanField(
        default=True,
        help_text=_(
            "Allow one person to hold this role together with another role in the same talk or "
            "shift. The automatic allocation only doubles up when nobody else is free. Turn this "
            "off for a role that needs someone's full attention, such as A/V.",
        ),
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Position on the staffing grid. Lower numbers come first."),
    )
    is_active = models.BooleanField(
        default=True,
        help_text=_(
            "Inactive roles are hidden from the grid and ignored by the allocation. "
            "Existing assignments are kept.",
        ),
    )

    objects: ClassVar[StaffRoleManager] = StaffRoleManager()

    class Meta:
        """Metadata for the StaffRole model."""

        verbose_name = _("Staff role")
        verbose_name_plural = _("Staff roles")
        ordering: ClassVar[list[str]] = ["order", "name"]
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(fields=["event", "name"], name="unique_staff_role_per_event"),
        ]

    def __str__(self) -> str:
        """Return the role name."""
        return self.name


class TalkRoleSlots(models.Model):
    """Overrides, for one talk, how many people a role needs."""

    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        related_name="role_slot_overrides",
    )
    role = models.ForeignKey(
        StaffRole,
        on_delete=models.CASCADE,
        related_name="slot_overrides",
    )
    slots = models.PositiveSmallIntegerField(
        help_text=_("People needed in this role for this talk. Use 0 for none."),
    )

    class Meta:
        """Metadata for the TalkRoleSlots model."""

        verbose_name = _("Staff slots for a talk")
        verbose_name_plural = _("Staff slots for talks")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(fields=["talk", "role"], name="unique_slot_override_per_talk"),
        ]

    def __str__(self) -> str:
        """Return the talk, role and slot count."""
        return f"{self.talk_id} / {self.role}: {self.slots}"

    def clean(self) -> None:
        """Reject a role that belongs to a different event than the talk."""
        super().clean()
        if self.talk_id and self.role_id and self.talk.event_id != self.role.event_id:
            raise ValidationError(_("The role belongs to a different event than this talk."))


class Station(models.Model):
    """
    A place where volunteers are needed that is not a talk room, such as the reception.

    Kept apart from ``talks.Room`` on purpose: rooms come from Pretalx and are shown on the public
    schedule, and a station must not appear there.
    """

    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_stations",
    )
    name = models.CharField(max_length=MAX_ROLE_NAME_LENGTH, help_text=_("For example 'Reception'"))
    description = models.TextField(
        blank=True,
        help_text=_("Where it is and what happens there. Shown to volunteers."),
    )
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Position on the staffing grid, after the rooms. Lower numbers come first."),
    )

    class Meta:
        """Metadata for the Station model."""

        verbose_name = _("Station")
        verbose_name_plural = _("Stations")
        ordering: ClassVar[list[str]] = ["order", "name"]
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(fields=["event", "name"], name="unique_station_per_event"),
        ]

    def __str__(self) -> str:
        """Return the station name."""
        return self.name


class Shift(models.Model):
    """One stretch of time at a station, with the people it needs given by ``ShiftRoleSlots``."""

    station = models.ForeignKey(Station, on_delete=models.CASCADE, related_name="shifts")
    start = models.DateTimeField()
    end = models.DateTimeField()

    class Meta:
        """Metadata for the Shift model."""

        verbose_name = _("Shift")
        verbose_name_plural = _("Shifts")
        ordering: ClassVar[list[str]] = ["start", "station__order", "station__name"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(start__lt=models.F("end")),
                name="shift_start_before_end",
            ),
        ]

    def __str__(self) -> str:
        """Return the station and the time."""
        return f"{self.station} {self.start:%Y-%m-%d %H:%M}-{self.end:%H:%M}"


class ShiftRoleSlots(models.Model):
    """How many people one shift needs in one role."""

    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="role_slots")
    role = models.ForeignKey(StaffRole, on_delete=models.CASCADE, related_name="shift_slots")
    slots = models.PositiveSmallIntegerField(
        default=1,
        help_text=_("People needed in this role during this shift."),
    )

    class Meta:
        """Metadata for the ShiftRoleSlots model."""

        verbose_name = _("Staff slots for a shift")
        verbose_name_plural = _("Staff slots for shifts")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(fields=["shift", "role"], name="unique_slots_per_shift_role"),
        ]

    def __str__(self) -> str:
        """Return the shift, role and slot count."""
        return f"{self.shift_id} / {self.role}: {self.slots}"

    def clean(self) -> None:
        """Accept only shift roles of the station's own event."""
        super().clean()
        if not (self.shift_id and self.role_id):
            return
        if self.role.event_id != self.shift.station.event_id:
            raise ValidationError(_("The role belongs to a different event than this shift."))
        if self.role.scope != StaffRole.Scope.SHIFTS:
            raise ValidationError(_("Only shift roles can be needed in a shift."))


class Assignment(models.Model):
    """
    One person filling one slot of one role in one duty: a talk or a shift.

    ``slot_index`` exists so the database itself refuses a second person in the same slot. A count
    check in Python would let two changes at the same moment both get the last slot. The same person
    may hold several roles in one duty (a chair who also keeps the time in a small room), but not
    two slots of the same role.

    Administrators decide who goes where, with two exceptions on the volunteer's side. A volunteer
    who cannot make it gives the spot up, which deletes the assignment and leaves a ``GivenUp`` for
    the administrators to see. And shortly before a duty starts, a volunteer may take an open spot
    themselves (``Source.TAKEN``), because at short notice nobody can wait for an administrator.
    """

    class Source(models.TextChoices):
        """How the assignment came to exist."""

        CLAIMED = "claimed", _("Session chair from before roles existed")
        MANUAL = "manual", _("Assigned by an administrator")
        AUTO = "auto", _("Automatic allocation")
        TAKEN = "taken", _("Taken by the volunteer shortly before the start")
        SWAPPED = "swapped", _("Swapped with another volunteer")

    class Flag(models.TextChoices):
        """Why an assignment is flagged as a problem."""

        AVAILABILITY = "availability", _("The volunteer is no longer available at this time")

    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="staff_assignments",
    )
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="assignments",
    )
    role = models.ForeignKey(
        StaffRole,
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    slot_index = models.PositiveSmallIntegerField(default=0)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staff_assignments",
    )
    source = models.CharField(
        max_length=10,
        choices=Source.choices,
        default=Source.MANUAL,
    )
    locked = models.BooleanField(
        default=False,
        help_text=_(
            "Keep this assignment when the automatic allocation runs again. Manual assignments "
            "are always kept.",
        ),
    )
    flag = models.CharField(
        max_length=15,
        choices=Flag.choices,
        blank=True,
        help_text=_(
            "Set when the volunteer's free time no longer covers this duty. An administrator "
            "decides.",
        ),
    )
    flagged_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # The allocation run that made this assignment, for automatic ones.
    run = models.ForeignKey(
        "staffing.AllocationRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignments",
    )
    reminder_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("When the pre-duty reminder email was sent for this assignment."),
    )
    checked_in_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("When an organizer checked this volunteer in on site."),
    )
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the Assignment model."""

        verbose_name = _("Staff assignment")
        verbose_name_plural = _("Staff assignments")
        ordering: ClassVar[list[str]] = ["talk_id", "shift_id", "role_id", "slot_index"]
        # A NULL never equals another NULL in a unique constraint, so the talk constraints say
        # nothing about shift rows, and the other way round.
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(talk__isnull=False, shift__isnull=True)
                | models.Q(talk__isnull=True, shift__isnull=False),
                name="assignment_is_for_a_talk_or_a_shift",
            ),
            models.UniqueConstraint(
                fields=["talk", "role", "slot_index"],
                name="unique_assignment_per_slot",
            ),
            models.UniqueConstraint(
                fields=["talk", "role", "user"],
                name="unique_assignment_per_role_and_user",
            ),
            models.UniqueConstraint(
                fields=["shift", "role", "slot_index"],
                name="unique_shift_assignment_per_slot",
            ),
            models.UniqueConstraint(
                fields=["shift", "role", "user"],
                name="unique_shift_assignment_per_role_and_user",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["user", "talk"]),
            models.Index(fields=["user", "shift"]),
        ]

    def __str__(self) -> str:
        """Return who does what, and where."""
        where = f"talk {self.talk_id}" if self.talk_id else f"shift {self.shift_id}"
        return f"{self.user} as {self.role} in {where}"

    @property
    def is_kept_on_rerun(self) -> bool:
        """Return whether a new automatic allocation must leave this assignment alone."""
        return self.locked or self.source != self.Source.AUTO


class GivenUp(models.Model):
    """
    A spot a volunteer gave up because they cannot make it, with their reason.

    Giving up frees the slot at once, so another volunteer can ask for it, or take it shortly before
    the start. This row is what the administrators see of it: who gave up which spot, and why, for
    as long as the spot stays open.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="given_up_spots",
    )
    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="given_up_spots",
    )
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="given_up_spots",
    )
    role = models.ForeignKey(StaffRole, on_delete=models.CASCADE, related_name="given_up_spots")
    slot_index = models.PositiveSmallIntegerField(default=0)
    reason = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the GivenUp model."""

        verbose_name = _("Given-up spot")
        verbose_name_plural = _("Given-up spots")
        ordering: ClassVar[list[str]] = ["-created_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(talk__isnull=False, shift__isnull=True)
                | models.Q(talk__isnull=True, shift__isnull=False),
                name="given_up_spot_is_in_a_talk_or_a_shift",
            ),
        ]

    def __str__(self) -> str:
        """Return who gave up which spot."""
        where = f"talk {self.talk_id}" if self.talk_id else f"shift {self.shift_id}"
        return f"{self.user} gave up {self.role} in {where}"


class Level(models.IntegerChoices):
    """
    How much a volunteer likes a place or a role.

    Lower is better, and Never rules it out.
    """

    FAVORITE = 1, _("Favorite")
    HAPPY = 2, _("Happy to")
    IF_NEEDED = 3, _("If needed")
    NEVER = 4, _("Never")


class VolunteerProfile(models.Model):
    """What one volunteer told us about how they want to help at one event."""

    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="volunteer_profiles",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="volunteer_profiles",
    )
    max_minutes_per_day = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=_("Most minutes on duty per day. Empty means no limit."),
    )
    note = models.CharField(
        max_length=500,
        blank=True,
        help_text=_("Anything the organizers should know."),
    )
    # When the volunteer first declared anything. Earlier wins a tie in the automatic allocation.
    submitted_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metadata for the VolunteerProfile model."""

        verbose_name = _("Volunteer profile")
        verbose_name_plural = _("Volunteer profiles")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(
                fields=["event", "user"],
                name="unique_volunteer_profile_per_event",
            ),
        ]

    def __str__(self) -> str:
        """Return the volunteer and the event."""
        return f"{self.user} @ {self.event}"


class Availability(models.Model):
    """
    A stretch of time during which a volunteer is free to help, wherever it is.

    Stored as a time range, not as links to talks, because the schedule moves. A range keeps meaning
    what the volunteer said ("Saturday from 9 to 13") when a talk is shifted. Time without any range
    is time the volunteer is not free. Where they would rather be is a separate answer, given once
    per place in ``PlacePreference``.
    """

    profile = models.ForeignKey(
        VolunteerProfile,
        on_delete=models.CASCADE,
        related_name="availabilities",
    )
    start = models.DateTimeField()
    end = models.DateTimeField()

    class Meta:
        """Metadata for the Availability model."""

        verbose_name = _("Availability")
        verbose_name_plural = _("Availabilities")
        ordering: ClassVar[list[str]] = ["start"]
        indexes: ClassVar[list[models.Index]] = [models.Index(fields=["profile", "start"])]
        constraints: ClassVar[list[models.CheckConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(start__lt=models.F("end")),
                name="availability_start_before_end",
            ),
        ]

    def __str__(self) -> str:
        """Return who is free and when."""
        return f"{self.profile.user}: {self.start} - {self.end}"


class PlacePreference(models.Model):
    """
    How much a volunteer likes one place: a talk room or a station.

    A place without a row counts as "Happy to".
    """

    profile = models.ForeignKey(
        VolunteerProfile,
        on_delete=models.CASCADE,
        related_name="place_preferences",
    )
    room = models.ForeignKey(
        "talks.Room",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="volunteer_preferences",
    )
    station = models.ForeignKey(
        Station,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="volunteer_preferences",
    )
    level = models.PositiveSmallIntegerField(choices=Level.choices, default=Level.HAPPY)

    class Meta:
        """Metadata for the PlacePreference model."""

        verbose_name = _("Place preference")
        verbose_name_plural = _("Place preferences")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(room__isnull=False, station__isnull=True)
                | models.Q(room__isnull=True, station__isnull=False),
                name="place_preference_is_for_a_room_or_a_station",
            ),
            models.UniqueConstraint(fields=["profile", "room"], name="unique_room_preference"),
            models.UniqueConstraint(
                fields=["profile", "station"],
                name="unique_station_preference",
            ),
        ]

    def __str__(self) -> str:
        """Return the volunteer, the place and the level."""
        place = f"room {self.room_id}" if self.room_id else f"station {self.station_id}"
        return f"{self.profile.user}: {place} {Level(self.level).label}"


class RolePreference(models.Model):
    """
    How much a volunteer likes one role.

    A role without a row counts as "Happy to".
    """

    profile = models.ForeignKey(
        VolunteerProfile,
        on_delete=models.CASCADE,
        related_name="role_preferences",
    )
    role = models.ForeignKey(
        StaffRole,
        on_delete=models.CASCADE,
        related_name="volunteer_preferences",
    )
    level = models.PositiveSmallIntegerField(choices=Level.choices, default=Level.HAPPY)

    class Meta:
        """Metadata for the RolePreference model."""

        verbose_name = _("Role preference")
        verbose_name_plural = _("Role preferences")
        constraints: ClassVar[list[models.UniqueConstraint]] = [
            models.UniqueConstraint(fields=["profile", "role"], name="unique_role_preference"),
        ]

    def __str__(self) -> str:
        """Return the volunteer, the role and the level."""
        return f"{self.profile.user}: {self.role} {Level(self.level).label}"


class Wish(models.Model):
    """
    What a volunteer said about one particular talk or shift: one row per volunteer and duty.

    A row holds a level for the duty itself, a plan to sit in a talk's audience ("attend"), or the
    note that they could not do the duty ("declined"). The level ranks parallel duties against each
    other ("this talk over the one next door", or "never this one") and overrides the level of the
    duty's place. It is the answer for duties the volunteer did not ask for; asks are ``Ask`` rows.
    Keeping these answers in one row means a duty can never carry two of them that disagree.

    Unlike availability, a wish follows its talk when the schedule moves: wanting to watch a
    friend's talk is about that talk, wherever it ends up.
    """

    class Kind(models.TextChoices):
        """What the volunteer said, besides a level."""

        ATTEND = "attend", _("Wants to sit in the audience")
        DECLINED = "declined", _("Could not do this duty")

    profile = models.ForeignKey(VolunteerProfile, on_delete=models.CASCADE, related_name="wishes")
    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="staff_wishes",
    )
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="wishes",
    )
    kind = models.CharField(max_length=10, choices=Kind.choices, blank=True)
    level = models.PositiveSmallIntegerField(
        choices=Level.choices,
        null=True,
        blank=True,
        help_text=_("How much they like this duty. Empty means the level of its place counts."),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the Wish model."""

        verbose_name = _("Wish")
        verbose_name_plural = _("Wishes")
        ordering: ClassVar[list[str]] = ["created_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(talk__isnull=False, shift__isnull=True)
                | models.Q(talk__isnull=True, shift__isnull=False),
                name="wish_is_for_a_talk_or_a_shift",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="attend") | models.Q(talk__isnull=False),
                name="only_a_talk_can_be_attended",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="attend") | models.Q(level__isnull=True),
                name="an_audience_plan_has_no_level",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="") | models.Q(level__isnull=False),
                name="wish_says_something",
            ),
            models.UniqueConstraint(fields=["profile", "talk"], name="unique_wish_per_talk"),
            models.UniqueConstraint(fields=["profile", "shift"], name="unique_wish_per_shift"),
        ]

    def __str__(self) -> str:
        """Return who wished what."""
        where = f"talk {self.talk_id}" if self.talk_id else f"shift {self.shift_id}"
        what = self.kind or (Level(self.level).label if self.level else "")
        return f"{self.profile.user}: {what} {where}"


class Ask(models.Model):
    """
    A volunteer's ask to fill one role in one talk or shift, for an administrator to decide.

    A volunteer can ask for several roles in one duty, and for duties at the same time. Asks whose
    times overlap form a group, since only one of them can be granted, and ``rank`` orders the
    group: the first is the one they want most. Groups are worked out from the times whenever they
    are read, so a talk that moves joins the right group. Ranks are only compared within a group,
    and a tie goes to the older ask.
    """

    profile = models.ForeignKey(VolunteerProfile, on_delete=models.CASCADE, related_name="asks")
    talk = models.ForeignKey(
        _TALK_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="staff_asks",
    )
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="asks",
    )
    role = models.ForeignKey(StaffRole, on_delete=models.CASCADE, related_name="asks")
    rank = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        """Metadata for the Ask model."""

        verbose_name = _("Ask")
        verbose_name_plural = _("Asks")
        ordering: ClassVar[list[str]] = ["rank", "created_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(talk__isnull=False, shift__isnull=True)
                | models.Q(talk__isnull=True, shift__isnull=False),
                name="ask_is_for_a_talk_or_a_shift",
            ),
            models.UniqueConstraint(
                fields=["profile", "talk", "role"],
                name="unique_ask_per_talk_and_role",
            ),
            models.UniqueConstraint(
                fields=["profile", "shift", "role"],
                name="unique_ask_per_shift_and_role",
            ),
        ]

    def __str__(self) -> str:
        """Return who asked for which role where."""
        where = f"talk {self.talk_id}" if self.talk_id else f"shift {self.shift_id}"
        return f"{self.profile.user}: {self.role} in {where} (#{self.rank})"


def _default_transition_minutes() -> int:
    """Return the site-wide default for the room-change time of a new settings row."""
    return int(settings.CHAIR_ROOM_TRANSITION_MINUTES)


def _default_take_window_minutes() -> int:
    """Return the site-wide default for when volunteers may take open spots themselves."""
    return int(settings.STAFFING_TAKE_WINDOW_MINUTES)


class StaffingSettings(models.Model):
    """
    How one event wants its staffing planned.

    An event without a row uses the defaults.
    """

    class Fairness(models.IntegerChoices):
        """How hard the automatic allocation tries to even out the load, as a percentage."""

        RELAXED = 50, _("Relaxed: preferences count more than an even load")
        NORMAL = 100, _("Normal")
        STRICT = 300, _("Strict: an even load counts more than preferences")

    event = models.OneToOneField(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="staffing_settings",
    )
    transition_minutes = models.PositiveSmallIntegerField(
        default=_default_transition_minutes,
        help_text=_(
            "Minutes a volunteer needs to get from one place to another. Two duties in different "
            "places (rooms or stations) with no more than this between them count as a tight "
            "change of place.",
        ),
    )
    take_window_minutes = models.PositiveSmallIntegerField(
        default=_default_take_window_minutes,
        help_text=_(
            "Minutes before a talk or shift starts from which a volunteer may take an open spot "
            "in it themselves, without an administrator. 0 turns this off.",
        ),
    )
    forbid_tight_changes = models.BooleanField(
        default=True,
        help_text=_(
            "Never plan a tight room change automatically, even if a slot stays empty. Turn this "
            "off to allow one when there is no other way to fill a slot. It is then listed as a "
            "warning.",
        ),
    )
    fairness = models.PositiveSmallIntegerField(
        choices=Fairness.choices,
        default=Fairness.NORMAL,
        help_text=_("How much an even load counts against the volunteers' preferences."),
    )
    reminder_minutes_before = models.PositiveSmallIntegerField(
        default=30,
        help_text=_(
            "Minutes before a duty starts to email the assigned volunteer. 0 disables reminders.",
        ),
    )

    notify_changes = models.BooleanField(
        default=True,
        help_text=_(
            "Email volunteers their duties when a plan is applied, and again when their duties "
            "change.",
        ),
    )

    class Meta:
        """Metadata for the StaffingSettings model."""

        verbose_name = _("Staffing settings")
        verbose_name_plural = _("Staffing settings")

    def __str__(self) -> str:
        """Return the event these settings belong to."""
        return f"Staffing settings for {self.event}"

    @classmethod
    def for_event(cls, event: Event) -> StaffingSettings:
        """Return the settings of *event*, or unsaved defaults when it has none."""
        return cls.objects.filter(event=event).first() or cls(event=event)


class AllocationRun(models.Model):
    """
    One run of the automatic allocation: first a preview, then applied or discarded.

    The proposal is stored with the run, so what an administrator applies is exactly what they
    looked at. ``input_hash`` is a fingerprint of everything the plan was computed from. Applying is
    refused when it no longer matches, because a plan for yesterday's schedule or preferences could
    double-book someone today.
    """

    class Mode(models.TextChoices):
        """How much of the existing staffing a run may change."""

        FULL = "full", _("Plan again: replace earlier automatic assignments that are not locked")
        FILL_GAPS = "fill_gaps", _("Only fill empty slots: keep every existing assignment")

    class Status(models.TextChoices):
        """Where a run is in its life."""

        RUNNING = "running", _("Running")
        PREVIEW = "preview", _("Preview")
        APPLIED = "applied", _("Applied")
        DISCARDED = "discarded", _("Discarded")
        FAILED = "failed", _("Failed")

    event = models.ForeignKey(
        _EVENT_MODEL,
        on_delete=models.CASCADE,
        related_name="allocation_runs",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.FULL)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    # Optional scope for partial re-allocation (e.g. one day or one room after no-shows).
    # Assignments outside this scope stay fixed and still count toward fairness and daily limits.
    scope_date = models.DateField(
        null=True,
        blank=True,
        help_text=_("Limit the run to duties on this day. Empty plans the whole event."),
    )
    scope_room = models.ForeignKey(
        _ROOM_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="allocation_runs",
        help_text=_("Limit the run to talks in this room. Empty plans all places."),
    )
    scope_station = models.ForeignKey(
        Station,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="allocation_runs",
        help_text=_("Limit the run to shifts at this station. Empty plans all places."),
    )
    # Search budget per day, in the solver's deterministic work units.
    effort = models.PositiveSmallIntegerField(default=30)
    input_hash = models.CharField(max_length=64, blank=True)
    # The moment the plan treated as now: talks before it were over. The staleness check rebuilds
    # the problem at this same moment, so only a real change can alter the fingerprint.
    planned_at = models.DateTimeField(null=True, blank=True)
    # "optimal" when proven best, "feasible" when the budget ran out first.
    solver_status = models.CharField(max_length=10, blank=True)
    seconds = models.FloatField(default=0)
    # The plan: new assignments, the automatic ones it keeps, and the ones it removes.
    proposal = models.JSONField(default=dict, blank=True)
    # Explanations: slots left short, requests not granted, tight changes, load per volunteer.
    report = models.JSONField(default=dict, blank=True)

    class Meta:
        """Metadata for the AllocationRun model."""

        verbose_name = _("Allocation run")
        verbose_name_plural = _("Allocation runs")
        ordering: ClassVar[list[str]] = ["-created_at"]

    def __str__(self) -> str:
        """Return the event, the time and the status of the run."""
        return f"{self.event} {self.created_at:%Y-%m-%d %H:%M} ({self.status})"

    @property
    def scope_label(self) -> str:
        """Return a short human label for the run's day/place scope, or '' for the whole event."""
        parts: list[str] = []
        if self.scope_date is not None:
            parts.append(self.scope_date.strftime("%a, %b %d"))
        if self.scope_room_id is not None and self.scope_room is not None:
            parts.append(self.scope_room.name)
        elif self.scope_station_id is not None and self.scope_station is not None:
            parts.append(self.scope_station.name)
        return " · ".join(parts)


def _new_calendar_token() -> str:
    """Return a 256-bit URL-safe random token for a volunteer's iCalendar feed."""
    return secrets.token_urlsafe(32)


class VolunteerCalendarToken(models.Model):
    """
    Revocable per-volunteer token backing the signed iCalendar duty feed URL.

    Calendar clients fetch subscribed ``.ics`` feeds without session cookies, so the feed URL
    carries a signed payload containing ``user_id`` and this token. Rotating or deleting this row
    invalidates every previously issued URL immediately.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="staffing_calendar_token",
    )
    token = models.CharField(max_length=64, unique=True, default=_new_calendar_token)
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(auto_now=True)

    class Meta:
        """Metadata for VolunteerCalendarToken."""

        verbose_name = _("Volunteer calendar token")
        verbose_name_plural = _("Volunteer calendar tokens")

    def __str__(self) -> str:
        """Return the owning volunteer."""
        return f"Calendar token for {self.user}"

    def rotate(self) -> str:
        """Replace the token in place, revoking any previously signed feed URL."""
        self.token = _new_calendar_token()
        self.save(update_fields=["token", "rotated_at"])
        return self.token


class DutyNotice(models.Model):
    """
    What one volunteer was last told about their duties at one event.

    A duty can change in many ways: a plan is applied, an organizer moves someone by hand, the
    schedule import moves a talk. Comparing what the volunteer was told with what is true now finds
    all of them, without each of those places having to remember to send an email. See ``notices``.
    """

    event = models.ForeignKey(_EVENT_MODEL, on_delete=models.CASCADE, related_name="duty_notices")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="duty_notices",
    )
    # Per duty ("talk:12"), what the volunteer knows: title, place, times and roles.
    told = models.JSONField(default=dict, blank=True)
    # The duties at the last look, while they differ from ``told``. An email goes out once they have
    # stayed the same for a while, so someone moved three times in five minutes gets one.
    pending = models.JSONField(null=True, blank=True)
    pending_since = models.DateTimeField(null=True, blank=True)
    # The duties named by an email that is being sent right now. They become ``told`` once it is
    # out, so an email lost because the server stopped is sent again.
    sending = models.JSONField(null=True, blank=True)
    sending_since = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Metadata for the DutyNotice model."""

        verbose_name = _("Duty notice")
        verbose_name_plural = _("Duty notices")
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(fields=["event", "user"], name="one_duty_notice_per_event"),
        ]

    def __str__(self) -> str:
        """Return who was told about which event."""
        return f"Duties of {self.user} at {self.event}"


class SwapOffer(models.Model):
    """
    An offer by an assigned volunteer to hand their spot to another event volunteer.

    Unlike ``GivenUp`` (which drops the assignment immediately and leaves the slot open), a swap
    offer keeps the original volunteer on duty until another eligible volunteer accepts it. Once
    accepted, the assignment transfers atomically with full conflict and role-combination checks.
    """

    class Status(models.TextChoices):
        """Lifecycle state of a swap offer."""

        OPEN = "open", _("Open")
        ACCEPTED = "accepted", _("Accepted")
        CANCELLED = "cancelled", _("Cancelled")

    assignment = models.ForeignKey(
        Assignment,
        on_delete=models.CASCADE,
        related_name="swap_offers",
    )
    offered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="swap_offers_made",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="swap_offers_received",
        help_text=_("Specific volunteer invited to take this spot, or blank for any volunteer."),
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.OPEN,
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="swap_offers_accepted",
    )
    note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Metadata for SwapOffer."""

        verbose_name = _("Swap offer")
        verbose_name_plural = _("Swap offers")
        ordering: ClassVar[list[str]] = ["-created_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["assignment"],
                condition=models.Q(status="open"),
                name="unique_open_swap_per_assignment",
            ),
        ]

    def __str__(self) -> str:
        """Return who offered which assignment and its status."""
        return f"Swap #{self.pk} ({self.status}): {self.assignment}"
