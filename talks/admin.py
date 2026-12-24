"""
Admin configuration for core talk models (Room, Streaming, Speaker, Talk).

Q&A admins live in ``talks.admin_qa``, and rating/saved admins in ``talks.admin_rating``.
"""

from collections import Counter
from typing import TYPE_CHECKING, Any, ClassVar, override

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Avg, Count, Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.translation import (
    gettext_lazy as _,
    ngettext,
)

from staffing.admin import TalkRoleSlotsInline
from utils.admin import log_changes

from .management.commands._pretalx.images import clear_generated_card, is_generated_card_name
from .models import Rating, Room, Speaker, Streaming, Talk, prefetch_streamings
from .people import comparable_name, link_profiles, same_name_not_linked, unlink_profiles
from .utils import pretalx_code_q


if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.admin.views.main import ChangeList
    from django.db.models import QuerySet
    from django.http import HttpRequest, HttpResponse
    from django_stubs_ext import StrOrPromise


# Keep Q&A, rating, and Pretalx admin modules imported so Django's autodiscovery
# registers them.
import talks.admin_pretalx as _admin_pretalx  # noqa: F401
import talks.admin_qa as _admin_qa  # noqa: F401
import talks.admin_rating as _admin_rating  # noqa: F401


def _annotated_count(obj: Room | Speaker, name: str) -> int:
    """
    Return the count that the admin's ``get_queryset`` put on *obj* as *name*.

    Without a fallback on purpose. ``getattr`` with a counting query as its default ran that query
    for every row, because the default is worked out before the lookup.
    """
    count: int = getattr(obj, name)
    return count


class TalkHasRatingCommentsFilter(admin.SimpleListFilter):
    """Filter talks by whether any of their ratings carries a comment."""

    title = _("Rating comments")
    parameter_name = "has_rating_comments"

    def lookups(
        self,
        request: HttpRequest,  # noqa: ARG002
        model_admin: Any,  # noqa: ARG002
    ) -> list[tuple[str, StrOrPromise]]:
        """Return the two-choice filter options."""
        return [
            ("yes", _("With comments")),
            ("no", _("Without comments")),
        ]

    def queryset(
        self,
        request: HttpRequest,  # noqa: ARG002
        queryset: QuerySet[Talk],
    ) -> QuerySet[Talk]:
        """Keep only talks that have (or don't have) at least one rating with a comment."""
        commented = Rating.objects.filter(talk=OuterRef("pk")).exclude(comment="")
        if self.value() == "yes":
            return queryset.filter(Exists(commented))
        if self.value() == "no":
            return queryset.filter(~Exists(commented))
        return queryset


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin[Room]):
    """
    Admin configuration for the Room model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        fieldsets: Field groupings for the admin form.
    """

    list_display = (
        "event",
        "name",
        "pretalx_id",
        "capacity",
        "talk_count",
        "streaming_count",
        "has_slido_link",
    )
    # Rooms are event-scoped and duplicate names can exist across events, so filtering
    # and ordering by event is how admins tell them apart.
    list_filter = ("event",)
    list_select_related = ("event",)
    search_fields = ("name", "description")
    # pretalx_id is managed by the importer (it is the rename match key); show it but
    # don't let it be edited by hand, which would break matching.
    readonly_fields: ClassVar[list[str]] = ["pretalx_id"]

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": ("event", "name", "description", "capacity"),
            },
        ),
        (
            _("Pretalx"),
            {
                "fields": ("pretalx_id",),
            },
        ),
        (
            _("Links"),
            {
                "fields": ("slido_link",),
            },
        ),
    ]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Room]:
        """Annotate queryset with counts to avoid N+1 queries."""
        return (
            super()
            .get_queryset(request)
            .annotate(
                _talk_count=Count("talks", distinct=True),
                _streaming_count=Count("streamings", distinct=True),
            )
        )

    @admin.display(description=_("Talk Count"), ordering="_talk_count")
    def talk_count(self, obj: Room) -> int:
        """Display the number of talks in this room."""
        return _annotated_count(obj, "_talk_count")

    @admin.display(description=_("Streaming Count"), ordering="_streaming_count")
    def streaming_count(self, obj: Room) -> int:
        """Display the number of streaming sessions for this room."""
        return _annotated_count(obj, "_streaming_count")

    @admin.display(boolean=True, description=_("Has Slido"))
    def has_slido_link(self, obj: Room) -> bool:
        """Display whether the room has a Slido link."""
        return bool(obj.slido_link)


@admin.register(Streaming)
class StreamingAdmin(admin.ModelAdmin[Streaming]):
    """
    Admin configuration for the Streaming model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        fieldsets: Field groupings for the admin form.
        autocomplete_fields: Fields to enable autocomplete interface.
    """

    list_display = (
        "room",
        "room_event",
        "start_time",
        "end_time",
        "formatted_video_link",
        "formatted_transcription_url",
    )
    # Room names can repeat across events, so expose the event to disambiguate.
    list_filter = ("room__event", "room", "start_time", "end_time")
    list_select_related = ("room", "room__event")
    search_fields = ("room__name", "video_link")
    autocomplete_fields: ClassVar[list[str]] = ["room"]

    @admin.display(description=_("Event"), ordering="room__event")
    def room_event(self, obj: Streaming) -> str:
        """Show the room's event so same-named rooms across events are distinguishable."""
        return str(obj.room.event)

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": ("room", "start_time", "end_time"),
            },
        ),
        (
            _("Media"),
            {
                "fields": ("video_link", "transcription_url"),
            },
        ),
    ]

    @admin.display(description=_("Video Link"))
    def formatted_video_link(self, obj: Streaming) -> str:
        """Display a formatted link to the video."""
        if obj.video_link:
            return format_html(
                '<a href="{}" target="_blank">{}</a>',
                obj.video_link,
                _("Video Link"),
            )
        return "-"

    @admin.display(description=_("Transcription"))
    def formatted_transcription_url(self, obj: Streaming) -> str:
        """Display a formatted link to the transcription."""
        if obj.transcription_url:
            return format_html(
                '<a href="{}" target="_blank">{}</a>',
                obj.transcription_url,
                _("Transcription"),
            )
        return "-"


# How many profiles one action may link. Nobody has more accounts than this, so a larger choice is a
# mistake, for example a whole page of the list.
MIN_PROFILES_TO_LINK, MAX_PROFILES_TO_LINK = 2, 5


class LinkedProfilesFilter(admin.SimpleListFilter):
    """Find profiles that are linked, and those that may have to be."""

    title = _("Linked profiles")
    parameter_name = "linked"

    def lookups(
        self,
        request: HttpRequest,  # noqa: ARG002
        model_admin: Any,  # noqa: ARG002
    ) -> list[tuple[str, StrOrPromise]]:
        """Return the two-choice filter options."""
        return [
            ("yes", _("Linked")),
            ("same-name", _("Same name, not linked")),
        ]

    def queryset(
        self,
        request: HttpRequest,  # noqa: ARG002
        queryset: QuerySet[Speaker],
    ) -> QuerySet[Speaker]:
        """Keep only the linked profiles, or those that share a name but are not linked."""
        if self.value() == "yes":
            return queryset.filter(person__isnull=False)
        if self.value() == "same-name":
            return queryset.filter(pk__in=same_name_not_linked())
        return queryset


@admin.register(Speaker)
class SpeakerAdmin(admin.ModelAdmin[Speaker]):
    """
    Admin configuration for the Speaker model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        fieldsets: Field groupings for the admin form.
    """

    list_display = (
        "name",
        "event",
        "display_avatar",
        "gender",
        "pronouns",
        "talk_count",
        "linked_profiles",
    )
    list_filter = ("event", LinkedProfilesFilter, "gender")
    search_fields = ("name", "biography", "pronouns")
    autocomplete_fields = ("user",)
    readonly_fields = ("linked_profiles",)
    actions = ("link_as_same_person", "unlink")

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": ("name", "event", "biography", "avatar"),
            },
        ),
        (
            _("Personal Information"),
            {
                "fields": ("gender", "gender_self_description", "pronouns"),
            },
        ),
        (
            _("Integration"),
            {
                "fields": ("pretalx_id", "user", "linked_profiles"),
                "classes": ("collapse",),
            },
        ),
    ]

    def get_queryset(self, request: HttpRequest) -> QuerySet[Speaker]:
        """Load the talk count and the linked profiles with the rows, to avoid N+1 queries."""
        return (
            super()
            .get_queryset(request)
            .annotate(_talk_count=Count("talks", distinct=True))
            .select_related("person", "event")
            .prefetch_related("person__profiles__event")
        )

    @admin.display(description=_("Avatar"))
    def display_avatar(self, obj: Speaker) -> str:
        """Display a thumbnail of the speaker's avatar in the admin list view."""
        if obj.photo_url:
            return format_html(
                '<img src="{}" width="50" height="50" style="border-radius: 50%;" alt="{}" />',
                obj.photo_url,
                _("Avatar of {}").format(obj.name),
            )
        return "-"

    @admin.display(description=_("Talk Count"), ordering="_talk_count")
    def talk_count(self, obj: Speaker) -> int:
        """Display the number of talks by this speaker."""
        return _annotated_count(obj, "_talk_count")

    @admin.display(description=_("Linked profiles"))
    def linked_profiles(self, obj: Speaker) -> str:
        """Link to the other profiles of the same person."""
        others: Iterable[Speaker] = () if obj.person is None else obj.person.profiles.all()
        links = format_html_join(
            ", ",
            '<a href="{}">{} ({})</a>',
            (
                (
                    reverse("admin:talks_speaker_change", args=[one.pk]),
                    one.name,
                    one.event or one.pretalx_id,
                )
                for one in others
                if one.pk != obj.pk
            ),
        )
        return links or "-"

    @admin.action(description=_("Link as the same person"), permissions=["change"])
    def link_as_same_person(self, request: HttpRequest, queryset: QuerySet[Speaker]) -> None:
        """Link the selected profiles, unless the choice looks like a mistake."""
        chosen = dict(queryset.values_list("pk", "name"))
        wrong_number = _("Select %(min)d to %(max)d profiles of one person.") % {
            "min": MIN_PROFILES_TO_LINK,
            "max": MAX_PROFILES_TO_LINK,
        }
        if not MIN_PROFILES_TO_LINK <= len(chosen) <= MAX_PROFILES_TO_LINK:
            self.message_user(request, wrong_number, messages.ERROR)
            return
        # Two pairs from the "Same name, not linked" filter would become one person.
        repeated = Counter(comparable_name(name) for name in chosen.values())
        if sum(count > 1 for count in repeated.values()) > 1:
            self.message_user(
                request,
                _("These are profiles of different people. Link one person at a time."),
                messages.ERROR,
            )
            return
        profiles = link_profiles(chosen.keys())
        if not profiles:  # Somebody deleted one of them a moment ago.
            self.message_user(request, wrong_number, messages.ERROR)
            return
        log_changes(request, profiles, "Linked to other profiles by an admin action.")
        self.message_user(
            request,
            _("Linked as the same person: %(profiles)s.")
            % {"profiles": ", ".join(f"{one.name} ({one.pretalx_id})" for one in profiles)},
            messages.SUCCESS,
        )

    @admin.action(description=_("Remove the link to other profiles"), permissions=["change"])
    def unlink(self, request: HttpRequest, queryset: QuerySet[Speaker]) -> None:
        """
        Take the selected profiles out of their links.

        The profiles themselves stay.
        """
        chosen = list(queryset.filter(person__isnull=False))
        count = unlink_profiles([speaker.pk for speaker in chosen])
        if count:
            log_changes(request, chosen, "Link to other profiles removed by an admin action.")
        self.message_user(
            request,
            ngettext("%(count)d profile unlinked.", "%(count)d profiles unlinked.", count)
            % {"count": count},
            messages.SUCCESS,
        )


class SpeakersOfEventField(forms.ModelMultipleChoiceField[Speaker]):
    """Names the event next to each speaker."""

    @override
    def label_from_instance(self, obj: Speaker) -> str:
        """Return the name of the speaker, with the event in brackets if there is one."""
        return f"{obj.name} ({obj.event})" if obj.event else obj.name


def _talk_changelist_class() -> type[ChangeList]:
    """
    Return a ``ChangeList`` that batch-loads the streaming for the rows on the page.

    The "Has Video" column calls ``Talk.has_recording``, which falls back to the talk's covering
    ``Streaming`` when the talk has no ``video_link`` of its own. That lookup is a query per row, so
    a page of 100 talks with no recordings yet (every talk, between the Pretalx import and the
    YouTube upload) cost 100 extra queries.

    ``get_results`` is the hook Django gives for this: it is where the page's rows are chosen, and
    it is the only place with both the paginated result list and a chance to touch it before the
    template iterates. The list has to be materialized first, because ``prefetch_streamings`` writes
    the cache onto instances and a queryset would rebuild them on the next iteration.

    Defined as a function, not a module-level class, so the import of Django's ``ChangeList`` stays
    inside a function the way ``ModelAdmin.get_changelist`` does it.
    """
    from django.contrib.admin.views.main import ChangeList  # noqa: PLC0415

    class TalkChangeList(ChangeList):  # type: ignore[misc]
        """A changelist that resolves each row's streaming in one query instead of N."""

        def get_results(self, request: HttpRequest) -> None:
            """Pick the page's rows as usual, then warm the streaming cache on them."""
            super().get_results(request)
            rows: list[Talk] = list(self.result_list)
            prefetch_streamings(rows)
            self.result_list = rows

    return TalkChangeList


@admin.register(Talk)
class TalkAdmin(admin.ModelAdmin[Talk]):
    """
    Admin configuration for the Talk model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        date_hierarchy: Field to use for date-based navigation.
        filter_horizontal: Many-to-many fields to display with a horizontal filter interface.
        fieldsets: Field groupings for the admin form.
        readonly_fields: Fields that cannot be edited in the admin.
        autocomplete_fields: Fields to enable autocomplete interface.
    """

    list_display = (
        "title",
        "presentation_type",
        "speaker_names",
        "start_time",
        "duration",
        "room_name",
        "track",
        "event",
        "is_upcoming",
        "has_video",
        "hide",
        "avg_rating",
        "num_ratings",
        "num_saves",
    )
    list_filter = (
        # Only what the listed talks use: a talk editor does not learn of other events here.
        ("event", admin.RelatedOnlyFieldListFilter),
        "presentation_type",
        ("room", admin.RelatedOnlyFieldListFilter),
        "track",
        "hide",
        "start_time",
        TalkHasRatingCommentsFilter,
    )
    search_fields = (
        "title",
        "abstract",
        "description",
        "speakers__name",
        "room__name",
    )
    # "pretalx_link" is deliberately absent: the admin searches every entry here with icontains, so
    # a term like "talk" or the event slug would match every talk that has a link. Pretalx codes are
    # handled by get_search_results below, which matches the whole code.
    date_hierarchy = "start_time"
    filter_horizontal = ("speakers",)
    inlines = (TalkRoleSlotsInline,)
    # room is a plain (non-autocomplete) FK field so its choices can be scoped to the
    # talk's event on the change form (see formfield_for_foreignkey). Autocomplete can't
    # be scoped by a sibling field. Cross-event picks are also rejected by Talk.clean().

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": (
                    "event",
                    "presentation_type",
                    "title",
                    "speakers",
                    "abstract",
                    "description",
                ),
            },
        ),
        (
            _("Scheduling"),
            {
                "fields": ("start_time", "duration", "room", "track"),
            },
        ),
        (
            _("Media"),
            {
                "fields": (
                    "external_image_url",
                    "image",
                    "image_locked",
                    "display_image_preview",
                ),
            },
        ),
        (
            _("Links"),
            {
                "fields": (
                    "pretalx_link",
                    "slido_link",
                    "video_link",
                    "video_start_time",
                    "display_active_streaming",
                    "transcription_url",
                ),
            },
        ),
        (
            _("Settings"),
            {
                "fields": ("hide", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    ]

    readonly_fields = (
        "created_at",
        "updated_at",
        "display_image_preview",
        "display_active_streaming",
    )

    @staticmethod
    def _edited_event_ids(request: HttpRequest) -> frozenset[int]:
        """Return the events whose talks the user edits by being a talk editor there."""
        user = request.user
        return getattr(user, "edited_event_ids", frozenset()) if user.is_active else frozenset()

    def _is_talk_editor(self, request: HttpRequest) -> bool:
        """
        Return whether the user is here only as a talk editor, without Django's permission.

        Asks the parent class, because the method of this one says yes to talk editors as well.
        """
        return not super().has_view_permission(request)

    def has_view_permission(self, request: HttpRequest, obj: Talk | None = None) -> bool:
        """Let talk editors see the talks of their events."""
        return super().has_view_permission(request, obj) or self._edits(request, obj)

    def has_change_permission(self, request: HttpRequest, obj: Talk | None = None) -> bool:
        """
        Let talk editors change the talks of their events.

        Adding and deleting stay closed.
        """
        return super().has_change_permission(request, obj) or self._edits(request, obj)

    def has_module_permission(self, request: HttpRequest) -> bool:
        """Show the talks on the admin's front page to talk editors."""
        return super().has_module_permission(request) or bool(self._edited_event_ids(request))

    def _edits(self, request: HttpRequest, talk: Talk | None) -> bool:
        """Return whether the user is a talk editor of the talk's event, or of any without one."""
        event_ids = self._edited_event_ids(request)
        return bool(event_ids) if talk is None else talk.event_id in event_ids

    def _changes_as_editor(self, request: HttpRequest) -> bool:
        """
        Return whether the user may change talks only as a talk editor.

        Differs from ``_is_talk_editor`` for someone who may see all talks by Django's permission,
        but change only those of the events they edit.
        """
        return not super().has_change_permission(request)

    def get_list_display(self, request: HttpRequest) -> Any:
        """Leave the ratings out for talk editors: those are for the moderators."""
        if not self._is_talk_editor(request):
            return self.list_display
        return [name for name in self.list_display if name not in ("avg_rating", "num_ratings")]

    def get_list_filter(self, request: HttpRequest) -> Any:
        """Leave out the filter on rating comments for talk editors as well."""
        if not self._is_talk_editor(request):
            return self.list_filter
        return [item for item in self.list_filter if item is not TalkHasRatingCommentsFilter]

    def get_readonly_fields(self, request: HttpRequest, obj: Talk | None = None) -> Any:
        """
        Keep talk editors from reaching into other events.

        They cannot move a talk there. Nor can they give it another Pretalx code: short links find a
        talk by its code across events, so a borrowed code would take over the link.
        """
        fields = super().get_readonly_fields(request, obj)
        if not self._changes_as_editor(request):
            return fields
        return [*fields, "event", "pretalx_link"]

    def history_view(
        self, request: HttpRequest, object_id: str, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Close the history to talk editors: it names people by their email address."""
        if self._is_talk_editor(request):
            raise PermissionDenied
        return super().history_view(request, object_id, extra_context)

    def render_change_form(
        self, request: HttpRequest, context: dict[str, Any], *args: Any, **kwargs: Any
    ) -> HttpResponse:
        """Tell the page whether to link to the history."""
        context["show_history"] = not self._is_talk_editor(request)
        return super().render_change_form(request, context, *args, **kwargs)

    def formfield_for_manytomany(self, db_field: Any, request: HttpRequest, **kwargs: Any) -> Any:
        """
        Offer the speakers with their event, and talk editors only those of their own events.

        Somebody who speaks at several events has a profile for each, all with the same name.
        """
        if db_field.name == "speakers":
            speakers = Speaker.objects.select_related("event")
            if self._changes_as_editor(request):
                # Also whoever already is on one of these talks, or saving the talk would fail.
                mine = self._edited_event_ids(request)
                speakers = speakers.filter(Q(event__in=mine) | Q(talks__event__in=mine)).distinct()
            kwargs["queryset"] = speakers
            kwargs["form_class"] = SpeakersOfEventField
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[ChangeList]:  # noqa: ARG002
        """Use the changelist that batch-loads streamings for the "Has Video" column."""
        return _talk_changelist_class()

    def save_model(self, request: HttpRequest, obj: Talk, form: Any, change: bool) -> None:  # noqa: FBT001
        """
        Lock an image uploaded here, so the next Pretalx import does not replace it.

        Before, the importer overwrote any image whenever the talk changed or a template was newer,
        so a hand-picked image lasted only until the next run.

        Clearing the image releases the lock, or the importer would never build a card for the talk
        again. A lock box the admin changed in the same save is their explicit choice and wins.

        Hiding a talk deletes its generated card. The web server hands out the file to anyone who
        noted its address. The next import with images draws a new one under another address. The
        same goes for a card that somebody clears or replaces here, because Django keeps the file.
        """
        old_image = ""
        if "image" in form.changed_data:
            # *obj* already has the new image, so ask the database for the old one.
            old_image = Talk.objects.filter(pk=obj.pk).values_list("image", flat=True).first() or ""
            if "image_locked" not in form.changed_data:
                obj.image_locked = bool(obj.image)
        super().save_model(request, obj, form, change)
        # An upload can get the old name when the old file was already missing.
        if old_image != obj.image.name and is_generated_card_name(old_image):
            storage = obj.image.storage
            transaction.on_commit(lambda: storage.delete(old_image))
        if obj.hide and "hide" in form.changed_data:
            clear_generated_card(obj)

    def get_queryset(self, request: HttpRequest) -> QuerySet[Talk]:
        """Prefetch related speakers and room, and keep talk editors to their own events."""
        talks = super().get_queryset(request)
        if self._is_talk_editor(request):
            talks = talks.filter(event__in=self._edited_event_ids(request))
        else:
            # Not for talk editors, who do not see ratings. Django accepts a filter on an annotation
            # in the address, so they could work out a talk's average from which talks remain.
            talks = talks.annotate(
                _average_rating=Avg("ratings__score"),
                _rating_count=Count("ratings", distinct=True),
            )
        return (
            talks.prefetch_related("speakers")
            # "event" is shown in list_display and is a non-null FK, so without it the
            # changelist runs one extra query per row to render Event.__str__.
            .select_related("room", "event")
            .annotate(_saved_count=Count("saved_by", distinct=True))
        )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[Talk],
        search_term: str,
    ) -> tuple[QuerySet[Talk], bool]:
        """Extend the changelist search so a whole Pretalx code finds its talk."""
        results, may_have_duplicates = super().get_search_results(request, queryset, search_term)
        code_match = pretalx_code_q(search_term.strip())
        # OR against the incoming queryset, not Talk.objects: the list filters are already applied
        # to it, and starting over would let a code search escape them.
        return results | queryset.filter(code_match), may_have_duplicates

    def formfield_for_foreignkey(
        self,
        db_field: Any,
        request: HttpRequest,
        **kwargs: Any,
    ) -> Any:
        """On the change form, limit the room choices to the talk's own event."""
        if db_field.name == "room" and request.resolver_match is not None:
            object_id = request.resolver_match.kwargs.get("object_id")
            if object_id:
                event_id = (
                    Talk.objects.filter(pk=object_id).values_list("event_id", flat=True).first()
                )
                if event_id is not None:
                    kwargs["queryset"] = Room.objects.filter(event_id=event_id)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description=_("Avg Rating"), ordering="_average_rating")
    def avg_rating(self, obj: Talk) -> str:
        """Display the average rating for this talk."""
        avg = getattr(obj, "_average_rating", None)
        if avg is None:
            return "-"
        return f"{avg:.1f}"

    @admin.display(description=_("# Ratings"), ordering="_rating_count")
    def num_ratings(self, obj: Talk) -> int:
        """Display the number of ratings for this talk."""
        return getattr(obj, "_rating_count", 0)

    @admin.display(description=_("# Saves"), ordering="_saved_count")
    def num_saves(self, obj: Talk) -> int:
        """Display the number of users who saved/bookmarked this talk."""
        return getattr(obj, "_saved_count", 0)

    @admin.display(description=_("Room"))
    def room_name(self, obj: Talk) -> str:
        """Display the room name or an empty string if no room is assigned."""
        return obj.room.name if obj.room else ""

    @admin.display(description=_("Image Preview"))
    def display_image_preview(self, obj: Talk) -> str:
        """Display a preview of the talk's image."""
        if obj.image:
            return format_html(
                '<img src="{}" width="200" height="150" alt="{}" />',
                obj.image.url,
                _("Preview of {}").format(obj.title),
            )
        if obj.external_image_url:
            return format_html(
                '<img src="{}" width="200" height="150" alt="{}" />',
                obj.external_image_url,
                _("Preview of {}").format(obj.title),
            )
        return "-"

    @admin.display(boolean=True, description=_("Upcoming"))
    def is_upcoming(self, obj: Talk) -> bool:
        """Display whether the talk is upcoming."""
        return obj.is_upcoming()

    @admin.display(boolean=True, description=_("Has Video"))
    def has_video(self, obj: Talk) -> bool:
        """
        Display whether the talk has a video link.

        Uses the viewer-independent accessor: this column reports on the catalogue, so it must not
        depend on who is looking, unlike ``get_video_link``.
        """
        return obj.has_recording()

    @admin.display(description=_("Active Streaming"))
    def display_active_streaming(self, obj: Talk) -> StrOrPromise:
        """Display information about the active streaming for this talk's time slot."""
        if not obj.room or not obj.start_time:
            return str(_("No room or time scheduled"))

        streaming = obj.get_streaming()
        if streaming:
            return format_html(
                str(_('Streaming from {} to {} - <a href="{}" target="_blank">Video Link</a>')),
                timezone.localtime(streaming.start_time).strftime("%H:%M"),
                timezone.localtime(streaming.end_time).strftime("%H:%M %Z"),
                streaming.video_link,
            )

        return _("No active streaming found for this time slot")
