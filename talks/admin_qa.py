"""
Admin configuration for Q&A models (Question, QuestionVote, Answer).

Split out from ``talks.admin`` so the Q&A admin classes live next to each other without pulling the
core Talk/Room/Speaker admins along.
"""

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import ActionLocation
from django.contrib.admin.helpers import ActionForm
from django.db import transaction
from django.db.models import Count, Exists, OuterRef
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from utils.admin import LIST_AND_FORM, log_changes

from .models_qa import Answer, Question, QuestionVote


if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest
    from django.utils.functional import _StrPromise as StrOrPromise


class AnswerInline(admin.TabularInline[Answer, Question]):
    """Inline admin for Answer model."""

    model = Answer
    extra = 1
    # A plain dropdown would list every account, once per answer row.
    autocomplete_fields = ("user",)
    fields = ("content", "user", "is_official", "created_at")
    readonly_fields = ("created_at",)


class _QuestionActionForm(ActionForm):
    """The action menu, with the time the page was opened."""

    shown_at = forms.FloatField(
        label="",
        required=False,
        initial=time.time,
        widget=forms.HiddenInput,
    )


def _page_opened_at(request: HttpRequest) -> datetime | None:
    """Return when the page was opened that sent this action, or None when it does not say."""
    for name in ("shown_at", f"{ActionLocation.CHANGE_FORM.value}-shown_at"):
        try:
            return datetime.fromtimestamp(float(request.POST[name]), tz=UTC)
        except KeyError, ValueError, OverflowError, OSError:
            continue
    return None


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin[Question]):
    """
    Admin configuration for the Question model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        actions: Custom admin actions.
        readonly_fields: Fields that cannot be edited in the admin.
        inlines: Related models to display inline.
        list_select_related: Related models to prefetch for list view optimization.
    """

    list_display = (
        "content_preview",
        "talk",
        "display_name",
        "vote_count",
        "status",
        "flag_reason",
        "has_answers",
        "created_at",
    )
    # By event, not by talk title. ``talk__title`` is a CharField at the end of the path, so
    # Django rendered it as an AllValuesFieldListFilter: one sidebar link per distinct title,
    # which for a conference is hundreds of links nobody scrolls through. The event is the
    # division a moderator actually triages by, and narrowing to one talk is what the search box
    # is for, since ``talk__title`` is already in ``search_fields``.
    list_filter = ("status", "created_at", "talk__event")
    search_fields = ("content", "user__email", "user__first_name", "user__last_name", "talk__title")
    actions = (
        "approve_questions",
        "mark_as_pending",
        "reject_questions",
        "mark_as_answered",
    )
    action_form = _QuestionActionForm
    readonly_fields = ("vote_count", "created_at", "updated_at")
    # A plain dropdown would list every talk and every account.
    autocomplete_fields = ("talk", "user")
    inlines = (AnswerInline,)
    list_select_related = ("talk", "user")

    def get_queryset(self, request: HttpRequest) -> QuerySet[Question]:
        """
        Annotate queryset with vote count and answer existence to avoid N+1 queries.

        Also prefetches the talk's speakers: the talk column prints ``Talk.__str__``, which lists
        them, and ``list_select_related`` cannot follow a many-to-many.
        """
        qs = super().get_queryset(request).prefetch_related("talk__speakers")
        return qs.annotate(
            votes_count=Count("votes"),
            _has_answers=Exists(Answer.objects.filter(question=OuterRef("pk"))),
        )

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": ("talk", "content", "status"),
            },
        ),
        (
            _("Author"),
            {
                "fields": ("user",),
            },
        ),
        (
            _("Metadata"),
            {
                "fields": ("vote_count", "created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    ]

    @admin.display(description=_("Question"))
    def content_preview(self, obj: Question) -> str:
        """Display a preview of the question content."""
        return str(obj)

    @admin.display(boolean=True, description=_("Has Answers"))
    def has_answers(self, obj: Question) -> bool:
        """Display whether the question has answers."""
        if hasattr(obj, "_has_answers"):
            return bool(obj._has_answers)  # noqa: SLF001
        return obj.has_answer

    @admin.display(description=_("Votes"))
    def vote_count(self, obj: Question) -> int:
        """Display the number of votes for this question."""
        return obj.vote_count

    def _bulk_set_status(
        self,
        request: HttpRequest,
        queryset: QuerySet[Question],
        status: Question.Status,
        message_template: StrOrPromise,
        *,
        clear_flag: bool = False,
    ) -> None:
        """
        Update *queryset*'s status and notify the admin user.

        ``clear_flag`` marks the decisions that put a question in front of everybody. Those leave
        out what was edited after the page was opened: nobody read that text yet.
        """
        fields: dict[str, Any] = {"status": status, "updated_at": timezone.now()}
        if clear_flag:
            fields["flag_reason"] = ""
        with transaction.atomic():
            # Not a lock on *queryset* itself: PostgreSQL refuses one on a query with a count.
            chosen = list(queryset.values_list("pk", flat=True))
            selected = Question.objects.select_for_update().filter(pk__in=chosen)
            shown_at = _page_opened_at(request) if clear_flag else None
            questions = [
                question
                for question in selected
                if shown_at is None or question.updated_at <= shown_at
            ]
            Question.objects.filter(pk__in=[question.pk for question in questions]).update(**fields)
            log_changes(request, questions, f"Set to {status.value} by an admin action.")
            skipped = len(selected) - len(questions)
        self.message_user(request, message_template % {"count": len(questions)})
        if skipped:
            self.message_user(
                request,
                _("%(count)d question(s) changed since you opened this page. Read them again.")
                % {"count": skipped},
                messages.WARNING,
            )

    @admin.action(
        description=_("Send this question back for review"),
        description_plural=_("Send selected questions back for review"),
        location=LIST_AND_FORM,
        permissions=["change"],
    )
    def mark_as_pending(self, request: HttpRequest, queryset: QuerySet[Question]) -> None:
        """Move selected questions back into the moderation queue."""
        self._bulk_set_status(
            request,
            queryset,
            Question.Status.PENDING,
            _("%(count)d question(s) are now pending review."),
        )

    @admin.action(
        description=_("Reject this question (hide from public)"),
        description_plural=_("Reject selected questions (hide from public)"),
        location=LIST_AND_FORM,
        permissions=["change"],
    )
    def reject_questions(self, request: HttpRequest, queryset: QuerySet[Question]) -> None:
        """Mark selected questions as rejected, hiding them from public view."""
        self._bulk_set_status(
            request,
            queryset,
            Question.Status.REJECTED,
            _("%(count)d question(s) have been rejected."),
        )

    @admin.action(
        description=_("Mark this question as answered"),
        description_plural=_("Mark selected questions as answered"),
        location=LIST_AND_FORM,
        permissions=["change"],
    )
    def mark_as_answered(self, request: HttpRequest, queryset: QuerySet[Question]) -> None:
        """Mark selected questions as answered, clearing any auto-flag like ``mark_as_answered``."""
        self._bulk_set_status(
            request,
            queryset,
            Question.Status.ANSWERED,
            _("%(count)d question(s) have been marked as answered."),
            clear_flag=True,
        )

    @admin.action(
        description=_("Approve this question"),
        description_plural=_("Approve selected questions"),
        location=LIST_AND_FORM,
        permissions=["change"],
    )
    def approve_questions(self, request: HttpRequest, queryset: QuerySet[Question]) -> None:
        """
        Mark selected questions as approved, clearing any auto-flag.

        Same rule as ``Question.approve()``, which is what the moderator button in the Q&A page
        calls: a moderator saying yes settles the matter. Without it, a question approved in bulk
        here kept the ``flag_reason`` the spam heuristics gave it, so the ``flag_reason`` column
        went on marking a question that had already been cleared.
        """
        self._bulk_set_status(
            request,
            queryset,
            Question.Status.APPROVED,
            _("%(count)d question(s) have been approved."),
            clear_flag=True,
        )


@admin.register(QuestionVote)
class QuestionVoteAdmin(admin.ModelAdmin[QuestionVote]):
    """
    Admin configuration for the QuestionVote model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        readonly_fields: Fields that cannot be edited in the admin.
    """

    list_display = ("question_preview", "user", "created_at")
    list_filter = ("created_at",)
    search_fields = ("question__content", "user__email")
    # A plain dropdown would list every question and every account.
    autocomplete_fields = ("question", "user")
    readonly_fields = ("created_at",)
    # Both columns dereference related rows; without this the changelist runs
    # an extra SELECT per row (one per ``question``, one per ``user``).
    list_select_related = ("question", "user")

    @admin.display(description=_("Question"))
    def question_preview(self, obj: QuestionVote) -> str:
        """Display a preview of the question content."""
        return str(obj.question)


@admin.register(Answer)
class AnswerAdmin(admin.ModelAdmin[Answer]):
    """
    Admin configuration for the Answer model.

    Attributes:
        list_display: Fields to display in the admin list view.
        list_filter: Fields to filter by in the admin list view.
        search_fields: Fields to search by in the admin list view.
        readonly_fields: Fields that cannot be edited in the admin.
        list_select_related: Related models to prefetch for list view optimization.
    """

    list_display = ("content_preview", "question_preview", "user", "is_official", "created_at")
    list_filter = ("is_official", "created_at")
    search_fields = ("content", "question__content", "user__email")
    # A plain dropdown would list every question and every account.
    autocomplete_fields = ("question", "user")
    readonly_fields = ("created_at", "updated_at")
    list_select_related = ("question", "user")

    fieldsets: ClassVar[list[Any]] = [
        (
            None,
            {
                "fields": ("question", "content", "user", "is_official"),
            },
        ),
        (
            _("Metadata"),
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    ]

    @admin.display(description=_("Answer"))
    def content_preview(self, obj: Answer) -> str:
        """Display a preview of the answer content."""
        return str(obj)

    @admin.display(description=_("Question"))
    def question_preview(self, obj: Answer) -> str:
        """Display a preview of the question content."""
        return str(obj.question)
