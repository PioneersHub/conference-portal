---
icon: lucide/presentation
---

# Talks

The talks area is the heart of the attendee experience. It lists every talk a visitor may see, lets
them search and filter, and links each row to a detail page with the abstract, speakers, links,
notes, QR codes, and (once available) the video. Everything is scoped through
`Talk.objects.accessible_to(user)`, so an attendee never sees a talk from a hidden event they did
not register for.

Read-only browsing views (`/talks/`, `/talks/schedule/`, `/talks/<id>/`, `/talks/speakers/`,
`/talks/kiosk/`, `/talks/<id>/calendar.ics`, and `/talks/<id>/qr.svg`) are reachable without logging
in for events whose visibility is `schedule_only` or `public` (see
[Event visibility](event-visibility.md)). Interactive features (Q&A, ratings, server-synced
bookmarks, private notes, and Open Spaces) always require authentication.

## Access scoping

Every query that drives these pages runs through `Talk.objects.accessible_to(user)`. Superusers see
every talk. Everyone else sees the talks of active events that they have access to (`user.events`),
that they work for (a volunteer, Q&A moderator, or talk editor), or that have `schedule_only` or
`public` visibility. Talks marked `hide=True` are left out. Because `Talk.event` is required, no
event-less talk can slip past the filter.

See
[`TalkQuerySet.accessible_to`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models.py).

## Talk list and dashboard

The talk list (`TalkListView`, served at `/talks/`) renders a single, scrollable column of talk
cards sorted by start time. Each card shows the title, speakers, a timing badge, date and room (with
live room capacity status when filling up or full), presentation type and track, a conflict badge
when the talk overlaps another one the visitor attends, and a row of action buttons.

Source:
[`talks/views.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/views.py),
template
[`templates/talks/talk_list.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/talks/talk_list.html).

### Timing badges

Each card is styled by the talk's timing relative to now, computed by `Talk.get_timing()` with a
five-minute margin:

- **Happening now** (orange): the current time falls within the talk's slot (plus or minus the
    margin).
- **Upcoming** (blue): the talk starts more than five minutes from now.
- **Completed** (gray): the talk ended more than five minutes ago.

A colored status bar on the left edge of each card mirrors the badge.

### Filters

The filter bar offers, in this order, dropdowns for event, day, room, presentation type, and track,
plus dropdowns for the status and for saved talks. The filter options are not hard-coded: they are
derived from the talks actually visible in the selected event and search scope, so an empty room or
a track with no talks never appears.

| Filter            | GET param           | Behavior                                              |
| ----------------- | ------------------- | ----------------------------------------------------- |
| Event             | `event`             | Numeric event id, or `all` for every accessible event |
| Day               | `date`              | ISO date (`YYYY-MM-DD`)                               |
| Room              | `room`              | Numeric room id                                       |
| Presentation type | `presentation_type` | One of the `Talk.PresentationType` values             |
| Track             | `track`             | Track name                                            |
| Status            | `status`            | `current`, `upcoming`, or `completed`                 |
| Saved             | `saved`             | `1` for bookmarked talks, `going` for attended ones   |

Room, day, track, and type are validated against the event-scoped queryset before they are applied,
and then combined into a single `.filter()`. This matters in two ways:

- A stale param left over from a previous event (for example a room id that belongs to another
    event) is silently dropped rather than producing a confusing empty list.
- Intersecting criteria are applied together, so "Room A + April 6" correctly returns nothing when
    no talk matches both, instead of widening the result.

The status filter reuses the same five-minute margin as the timing badges: `current` matches talks
whose slot overlaps now, `upcoming` matches talks starting after the margin, and `completed` matches
talks that ended before it.

!!! info "When no event is selected"

    An empty or garbage `event` param (for example `?event=abc`) falls back to the resolved default
    event for the session rather than showing every event. The default event slug for this deployment is
    `pyconde-pydata-2026`.

### Full-text search

The search box queries across three scopes, toggled by the Title, Description, and Author
checkboxes:

- **Title**: `title__icontains`.
- **Description**: matches `description` or `abstract` (both fields).
- **Author**: matches any speaker name (`speakers__name__icontains`).

When no scope is checked (or the special `all` scope is used) all three are searched. Matched terms
are highlighted in the title and speaker name via the `highlight` template filter.

Search and filters compose: the search narrows the queryset first, then the filters apply on top.

#### How the term is matched

Two checkboxes under "Matching" decide how strict the match is. Both are off by default, which is
the substring search described above.

| Switch         | GET param        | Behavior                                      |
| -------------- | ---------------- | --------------------------------------------- |
| Whole word     | `whole_word`     | `1` matches only where a word starts and ends |
| Case sensitive | `case_sensitive` | `1` matches the exact casing typed            |

They exist for short acronyms. As a substring, "AST" also returns "fast", "Sebastian" and
"astronomy"; whole word returns the module.

`talks/search.py` holds both switches in a `SearchOptions` dataclass, which builds the `Q` for the
talk list and does the same match in Python for the schedule (which filters an in-memory list, not a
queryset). The two paths have to agree, so they share the pattern.

Once either switch is on, the query goes to the regex lookup (`iregex`, or `regex` when case
sensitive) instead of `icontains`, and the term is escaped, so a query is never read as a pattern.
Two details are load-bearing:

- The whole-word pattern is `(^|[^\w])term([^\w]|$)`, not `\b`. Python's `re` (SQLite) reads `\b` as
    a word boundary; PostgreSQL reads it as a backspace, so a `\b` pattern would match in
    development and match nothing in production.
- Case-sensitive search uses the regex lookup rather than `contains` because SQLite's `LIKE` ignores
    case for ASCII: `contains` there behaves like `icontains` and the switch would appear to do
    nothing in development.

The pretalx code is matched whole either way, so neither switch narrows it.

### Dashboard statistics

The `dashboard_stats` view renders a small per-event summary used on the dashboard: total talks,
today's talks, and the number of talks with an available recording. A single event renders as three
stat cards (via the `stat_card` inclusion tag); multiple events render as a per-event table with a
totals row. The "available recordings" count follows `Talk.has_recording()`, so it reflects both
talks with their own `video_link` and talks covered by a live streaming session.

The response is not cached on purpose. Anonymous visitors can share a cookie header, or have none,
so a cache that varies on the cookie could show them a member's totals.

### Upcoming talks

The `upcoming_talks` view returns the next eight talks starting after now, scoped to the user's
events, with Today/Tomorrow badges. It is not cached, for the same reason.

## Talk detail page

The detail page (`TalkDetailView`, at `/talks/<id>/`) shows everything about one talk. The template
is
[`templates/talks/talk_detail.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/talks/talk_detail.html).

It includes:

- **Header**: title, speaker names (linking to the in-app speaker directory at
    `/talks/speakers/<id>/`), a bookmark button, and an "Attend" button. For volunteers, one line
    per [staff role](staffing.md) names who holds it, and one-tap room capacity buttons let room
    staff mark a room Open, Filling up, or Full.
- **Metadata box**: date, start and end time, room (with live capacity badge when filling or full),
    presentation type badge, and track badge.
- **Video embed**: when `get_video_link()` returns a URL, the talk is shown in a responsive 16:9
    iframe. See [Live streaming](streaming.md) for where that link comes from.
- **Jump-to-start control**: for recordings with a computed start offset, a "Jump to" button seeks
    the player to the estimated start of the talk. For a still-live stream it shows a manual-skip
    hint instead. The seek is wired up with the Vimeo or YouTube player API depending on the
    provider.
- **Transcription**: a collapsible iframe plus a link, shown when `get_transcription_url()` resolves
    (from the talk or its streaming session).
- **Description & speakers**: the full description and speaker biographies, rendered from Markdown.
- **Rating widget**: see [Ratings](ratings.md).
- **Rating comments**: a superuser-only section listing attendee comments, ordered newest first.
- **Private notes**: signed-in attendees can save private per-talk Markdown notes and export all
    their notes at `/talks/notes/export.md`.
- **Action buttons & QR codes**: "View on Pretalx", "Questions & Answers" (see
    [Questions and answers](questions.md)), "Add to Calendar (.ics)", transcription link when
    available, a Web Share / copy-link button, and collapsible SVG QR codes (`/talks/<id>/qr.svg`
    and `/talks/<id>/questions/qr.svg`).

### Rating summary visibility

Whether the aggregate star rating shows on the detail and list pages is controlled per event by
`Event.show_rating_summary`, with moderators always allowed to see it. Visitors who are not signed
in never see it. When the "all events" scope is selected there is no single event to read the flag
from, so the summary defaults to hidden rather than silently bypassing a per-event opt-out.

### ID or Pretalx redirect

`talk_redirect_view` resolves a path segment that may be either a numeric talk id or a Pretalx
submission code, and redirects to the canonical detail URL. This lets a Pretalx link such as
`/talks/ABCDEF/` land on the right talk. The same pattern exists for the Q&A page.

## Speaker directory

The directory (`/talks/speakers/`) lists the speakers who have a talk the visitor may see. The page
of a speaker (`/talks/speakers/<id>/`) shows the biography and all of those talks, grouped by event
with the newest event first.

### Speakers with several profiles

Somebody who speaks at two events has a profile for each, with the biography and photo of that
event. So a new biography does not change the page of a past event, and does not show before the new
event is public.

The import links the profiles of one Pretalx account by itself. For a speaker who used a new account
for the next event, organizers link the profiles, without merging them:

1. Open **Speakers** on the admin site and choose the filter **Same name, not linked**. Somebody who
    changed their name does not appear there: use the search instead.
2. Select the profiles of one person and run the action **Link as the same person**.

The action **Remove the link to other profiles** takes the selected profiles out again.

After that, the page of each profile lists the talks of all linked profiles, but keeps its own photo
and biography. With all events selected, the directory shows the person once, with the profile of
the newest talk. Talks and profiles from events that the visitor may not see stay hidden.

Profiles with different Pretalx accounts are never linked automatically, because two people can have
the same name. A link that you removed does not come back with the next import.

## Saved talks, conflicts, and calendar feeds

A talk has two buttons, because "I want to see this" and "I am there while it runs" are different
things:

- The **bookmark** saves a talk. Many attendees use it as a list of recordings to watch later, so it
    never leads to a conflict warning.
- **Attend** says that they follow the talk while it runs, in the room or online. The marked button
    reads "Attending", and "Attended" once the talk is over. It also bookmarks the talk. Taking it
    back keeps the bookmark, and removing the bookmark takes it back.

Any visitor can bookmark talks. For signed-in attendees, bookmarks are stored in `SavedTalk` (with a
unique `(user, talk)` constraint); anonymous visitors save talks in browser `localStorage` and merge
them automatically upon login. "Attend" needs an account and is the `going` field of the same row.
The button is only for a talk that has a time slot. For a past talk it reads "I attended", for
somebody who was there without planning it. A mark made before a talk is not taken back when the
attendee stays away, so the marks are a personal list and no attendance figures.

When two talks that a user attends overlap, a banner names them and their cards show a "Conflict"
badge. The list and the home page name the overlaps of all events, the schedule those of the day it
shows, and the page of a talk only its own. Talks that are over are left out.

The saved list (`?saved=1`, on the talk list and the schedule) has a switch between all saved talks
and the ones the user attends or attended (`?saved=going`). Only the latter are in the calendar:
attendees can export a one-time `.ics` file (`/talks/saved/calendar.ics`) or create a revocable
`webcal://` subscription feed on their profile page.

Source:
[`talks/views_saved.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/views_saved.py),
[`talks/attendance.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/attendance.py),
model
[`talks/models_rating.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models_rating.py).

Both endpoints accept only POST. `toggle_save_talk` flips the bookmark. `toggle_going` sets the
state that the button asks for (`?going=1` or `?going=0`), so a repeated or outdated tap changes
nothing. The buttons appear on the detail page, every list card, and every schedule card.

To keep list rendering fast, the views load the current user's marks once per page
(`SavedTalk.marks_for`) and the template tests membership with the `is_in` filter rather than
querying per row.

!!! tip "Saved-tags helper"

    The `saved_tags` template library exposes a single `is_in` filter used as
    `{{ talk.pk|is_in:saved_talk_ids }}`. It returns `False` (instead of raising) when the container is
    not iterable, so a template never breaks on an unexpected value.

## HTMX-driven updates

The talk pages lean on HTMX so common interactions happen without a full page reload.

- **Search and filters**: both forms issue `hx-get` requests to the list view and swap only the
    `#talks-container`. The view detects the HTMX request and returns the `#talk-list` template
    fragment instead of the whole page. Typing in the search box debounces 300 ms; changing any
    dropdown fires immediately.
- **Filter sync**: when the event changes, the list fragment re-renders every other dropdown
    out-of-band (`hx-swap-oob`) so the day, room, type, track, and status options stay consistent
    with the new event.
- **URL push**: `hx-push-url="true"` keeps the address bar in sync, so a filtered view is
    bookmarkable and survives a refresh.
- **Auto-refresh**: the container re-fetches every 300 seconds so timing badges (Happening now /
    Upcoming / Completed) stay current during the event. The list carries a fingerprint of what it
    shows (`talks/list_fingerprint.py`), and the poll sends it back. While nothing changed, the view
    answers 204 and htmx keeps the page, so an unchanged poll costs a few aggregate queries instead
    of a full render. A tab in the background skips the poll and polls once when it is shown again.
- **Bookmark and "Attend"**: each button posts to its own endpoint and swaps both with the updated
    state. The answer also updates the clash banner out-of-band. Schedule cards use a compact
    icon-only partial; list and detail pages use the labeled button. The view picks the partial
    based on the `HX-Target` header.

For non-HTMX clients every endpoint degrades gracefully: the two toggles flash a message and
redirect back to the detail page.
