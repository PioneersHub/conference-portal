"""Private per-talk attendee note endpoints and Markdown export."""

from typing import TYPE_CHECKING, cast

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST, require_safe

from utils.params import parse_id

from .models import Talk
from .models_rating import NOTE_MAX_LENGTH, TalkNote
from .utils import wants_htmx_fragment


if TYPE_CHECKING:
    from users.models import CustomUser


@login_required
@require_POST
def save_talk_note(request: HttpRequest, talk_id: int) -> HttpResponse:
    """Create, update, or clear the logged-in attendee's private note on an accessible talk."""
    user = cast("CustomUser", request.user)
    talk = get_object_or_404(Talk.objects.accessible_to(user), pk=talk_id)
    content = request.POST.get("content", "").strip()[:NOTE_MAX_LENGTH]

    note: TalkNote | None = None
    if content:
        note, _created = TalkNote.objects.update_or_create(
            user=user,
            talk=talk,
            defaults={"content": content},
        )
    else:
        TalkNote.objects.filter(user=user, talk=talk).delete()

    if wants_htmx_fragment(request):
        return render(
            request,
            "talks/partials/note_widget.html",
            {"talk": talk, "user_note": note, "note_saved": True},
        )
    return redirect("talk_detail", pk=talk.pk)


@login_required
@require_safe
def export_notes_markdown(request: HttpRequest) -> HttpResponse:
    """Download all of the logged-in attendee's private talk notes as a single Markdown file."""
    user = cast("CustomUser", request.user)
    accessible = Talk.objects.accessible_to(user)
    notes = (
        TalkNote.objects.filter(user=user, talk__in=accessible)
        .select_related("talk", "talk__event", "talk__room")
        .prefetch_related("talk__speakers")
        .order_by("talk__start_time", "talk__title")
    )
    event_id = parse_id(request.GET.get("event"))
    if event_id is not None:
        notes = notes.filter(talk__event_id=event_id)

    lines: list[str] = ["# My Conference Notes", ""]
    note_list = list(notes)
    if not note_list:
        lines.extend(["_No notes saved yet._", ""])
    for note in note_list:
        talk = note.talk
        talk_url = request.build_absolute_uri(reverse("talk_detail", kwargs={"pk": talk.pk}))
        meta_parts: list[str] = [talk.event.name]
        if talk.speaker_names:
            meta_parts.append(talk.speaker_names)
        if talk.is_scheduled:
            meta_parts.append(timezone.localtime(talk.start_time).strftime("%Y-%m-%d %H:%M"))
        if talk.room:
            meta_parts.append(talk.room.name)
        lines.extend(
            [
                f"## {talk.title}",
                "",
                f"- {' | '.join(meta_parts)}",
                f"- {talk_url}",
                "",
                note.content.strip(),
                "",
            ],
        )

    response = HttpResponse(
        "\n".join(lines),
        content_type="text/markdown; charset=utf-8",
    )
    response["Content-Disposition"] = 'attachment; filename="conference-notes.md"'
    response["Cache-Control"] = "private, no-store"
    return response
