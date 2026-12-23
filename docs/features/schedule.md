---
icon: lucide/calendar
---

# Schedule

The schedule is a Pretalx-style grid: time runs down the left, rooms run across the top, and each
talk is a card whose height is proportional to its duration. Overlapping talks in different rooms
sit side by side, so an attendee can see at a glance what is on at any moment and switch days with
one click.

Source:
[`talks/views_schedule.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/views_schedule.py),
grid helpers
[`talks/grid_utils.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/grid_utils.py),
template
[`templates/talks/schedule.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/talks/schedule.html).
The view is served at `/talks/schedule/`. Like the talk list, it is open without login for events
whose visibility is `schedule_only` or `public`, and scopes every row through
`Talk.objects.accessible_to(user)`. A chrome-free "Happening Now / Up Next" signage view for room
monitors also lives at `/talks/kiosk/` and `/talks/kiosk/<room-id>/`. It only looks 24 hours ahead,
so a room whose next talk is later than that shows no "Up Next".

## How a day is chosen

The available days are the distinct dates that have scheduled talks in the user's event scope. Talks
left at the `FAR_FUTURE` sentinel start time (imported but not yet slotted) are excluded by the
`scheduled()` queryset, so they never create a phantom day.

The selected day is resolved in this order:

1. The `?date` param, if it is a valid available date.
2. Today, if today has talks.
3. Otherwise the first available day.

A horizontal day picker at the top of the page links each day with a `date` querystring, and the
active day is highlighted.

## How the grid is built

The grid is plain CSS Grid driven by named row lines. The layout work happens in `grid_utils.py` and
is shared with the [staffing grid](#staffing-grid).

### Rows from time boundaries

`build_grid_slices` collects every talk start time and end time for the day into a set of unique
boundaries, sorts them, and emits one named grid line per boundary (for example `[t-0930]`). The gap
between consecutive boundaries becomes the row height at 2 px per minute, with a 20 px minimum, so a
45-minute talk is visibly taller than a 15-minute lightning slot. Times are converted to local time
before naming, so the labels match the venue clock.

`build_time_labels` produces the left-column labels (`HH:MM`) from those same boundaries, skipping
the final boundary because it is only an end time with no row beneath it.

### Columns from rooms

Rooms are collected from the day's talks, de-duplicated, and sorted by name. Column 1 is reserved
for the time labels, so the first room lands in column 2. Each talk is then placed with a
`grid-area` of `row-start / column / row-end`, where the row names come from `grid_line_name(start)`
and `grid_line_name(start + duration)`.

```mermaid
graph LR
    A[Day's talks] --> B[Collect start/end boundaries]
    B --> C["build_grid_slices: named rows + heights"]
    B --> D["build_time_labels: HH:MM labels"]
    A --> E[Collect + sort rooms into columns]
    C --> F[grid-area per talk card]
    E --> F
```

### Streaming prefetch

The talks for the day are loaded with `with_video_access(user)`, which batch-loads every covering
streaming session in one query, caches it on each talk, and resolves the recording gate. Without
this, the per-card calls to `get_video_link()`, `get_transcription_url()`, and
`has_active_streaming()` would each fan out into a separate query per row.

## Card rendering and current-talk highlighting

Each card links to the talk detail page and shows the title (clamped to two lines), speaker names, a
presentation-type badge, a duration badge in minutes, and a conflict badge when the talk overlaps
another one the user attends. Room headers and agenda cards also surface live room capacity badges
(`Filling up` or `Room full`) when set by room volunteers. A bookmark and an "Attend" toggle sit in
the top-right corner, and on mobile phones an agenda view with a "Jump to Now" button is shown by
default with a toggle to switch to the full grid (`?view=grid`).

The card is tinted by the same timing logic used on the talk list:

- **Happening now**: orange background with an orange left border (`talk.is_current`).
- **Upcoming**: blue background with a blue left border (`talk.is_upcoming`).
- **Past**: gray background with a gray left border.

This makes the "now" line of the conference easy to spot while scrolling the grid.

## Filtering

The schedule has its own filter bar (search box, presentation type, track, and saved talks). Unlike
the talk list, these filters are applied in Python against the already-built grid items rather than
at the database level, because the grid is constructed for the whole day first:

- **Search** matches the talk title or speaker names (case-insensitive substring), or the whole
    pretalx code. The "Whole word" and "Case sensitive" checkboxes narrow it exactly as they do on
    the talk list: both views share `SearchOptions` (see [Talks](talks.md#how-the-term-is-matched)),
    so the same query cannot return different talks here.
- **Track** and **presentation type** match exactly.
- **Saved only** keeps the talks the current user bookmarked, and **Attending or attended** only the
    ones they marked that way.

When no filter is active the full day is shown. When filters remove every talk, the page shows "No
talks match your filters" rather than the empty-day message, so the attendee knows the day has
content they have filtered out. An attendee who filters by "Attending or attended" and has not
marked any talk yet is told how to do that instead.

The event dropdown is always visible and reloads the page with a new `event` scope; an empty
selection falls back to the default event.

## Staffing grid

Volunteers have a parallel grid at `/staffing/` that reuses the same CSS Grid layout. It shows who
fills each staff role of each talk, and of each shift at a station such as the reception. The page,
its rules, and the automatic allocation are described in [Staffing](staffing.md).
