---
icon: lucide/terminal
---

# Management commands

This project ships eight custom Django management commands. Five cover the content pipeline: pulling
talks and speakers from Pretalx, attaching livestream URLs from a Google Sheet, backfilling
recorded-video links from Vimeo or from a YouTube ID map, and seeding a development database with
realistic fake data. Two cover volunteer staffing (`allocate_staff` and `send_staffing_reminders`),
and one (`createuser`) creates passwordless attendee accounts from the CLI.

Run any command through `uv` in development:

```bash
uv run python manage.py <command> [flags]
```

In a deployed container the project is on the path, so the `uv run` prefix is not needed:

```bash
python manage.py <command> [flags]
```

Every command that imports from an external source (`import_pretalx_talks`, `sync_speaker_photos`,
`import_livestream_urls`, `update_video_links`, `update_youtube_links`) and
`send_staffing_reminders` support `--dry-run`, which computes and reports without writing or sending
email. Use it to preview a run before letting it touch live data.

| Command                                               | Source                     | Writes to                                |
| ----------------------------------------------------- | -------------------------- | ---------------------------------------- |
| [`import_pretalx_talks`](#import_pretalx_talks)       | Pretalx REST API           | Talks, Speakers, Rooms, Events           |
| [`sync_speaker_photos`](#sync_speaker_photos)         | Pretalx REST API           | Speaker photos                           |
| [`import_livestream_urls`](#import_livestream_urls)   | Google Sheet (xlsx export) | Streamings                               |
| [`update_video_links`](#update_video_links)           | Vimeo API                  | Talk video links                         |
| [`update_youtube_links`](#update_youtube_links)       | Local JSON map             | Talk video links                         |
| [`generate_fake_talks`](#generate_fake_talks)         | Faker (local generator)    | Talks, Speakers, Rooms, Streamings       |
| [`allocate_staff`](#allocate_staff)                   | Volunteer preferences      | Allocation runs, staff assignments       |
| [`send_staffing_reminders`](#send_staffing_reminders) | Upcoming assignments       | Emails, `reminder_sent_at`, `DutyNotice` |
| [`createuser`](#createuser)                           | CLI `--email`              | `CustomUser` (passwordless)              |

!!! info "Where the env defaults come from"

    Most flags default to a Django setting (for example `--api-token` defaults to `PRETALX_API_TOKEN`).
    Those settings are populated from environment variables, which in development live in
    [`django-vars.env`](https://github.com/PioneersHub/conference-portal/blob/main/django-vars.env).
    Passing a flag on the command line always overrides the setting.

## `import_pretalx_talks`

Imports talks and speakers from the Pretalx REST API into the local database. This is the workhorse
command and the one you run most often. It is idempotent: a second run against an unchanged Pretalx
event makes no database writes and regenerates no social cards.

This page documents the flags and a few quick recipes. For the operator deep dive (sync modes,
change detection, event-scoped rooms, image regeneration, the detect-and-review workflow, the email
digest, and scheduling), see [Pretalx sync](pretalx-sync.md).

### Purpose

- Create new `Talk` and `Speaker` rows for Pretalx submissions not yet in the database.
- Update existing rows when a field or speaker association changed, writing only the fields that
    actually differ so manual local edits to other fields survive.
- Delete talks whose submission is no longer confirmed or accepted (for example withdrawn), except
    hidden talks.
- Warn about talks whose submission Pretalx no longer returns at all, and record them for review.
    These talks are never deleted automatically.
- Generate (or refresh) the social-card image for each talk.
- Optionally run in detect-only mode that records reviewable diffs instead of mutating live data.

### Usage

```bash
uv run python manage.py import_pretalx_talks \
  --pretalx-event-url https://pretalx.com/my-event/ \
  --event-slug my-event \
  --api-token TOKEN
```

When `--event-slug` is omitted it falls back to the `DEFAULT_EVENT` setting (`pyconde-pydata-2026`).
When `--api-token` is omitted it uses `PRETALX_API_TOKEN`. The event URL falls back to the
`Event.pretalx_url` field, then to `https://pretalx.com/<event-slug>`.

### Flags

| Flag                             | Default                          | What it does                                                                                           |
| -------------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `--pretalx-event-url`            | `""`                             | Base event URL on Pretalx, used to build talk links. Falls back to the `Event.pretalx_url` field.      |
| `--event-slug`                   | `DEFAULT_EVENT` setting          | Event slug in the Django app. Not necessarily the same as the Pretalx slug.                            |
| `--event-name`                   | `""`                             | Human-readable name used when creating a new `Event`. When set, skips fetching the name from Pretalx.  |
| `--api-token`                    | `PRETALX_API_TOKEN` setting      | API token for the Pretalx API.                                                                         |
| `--no-update`                    | off                              | Leave existing talks and speakers alone, also withdrawn talks. New rows are still created.             |
| `--dry-run`                      | off                              | Simulate the import without saving to the database.                                                    |
| `--detect-only`                  | off                              | Record diffs as `PendingPretalxChange` rows for admin review without mutating live data.               |
| `--max-retries`                  | `3`                              | Tries per request (first included) on a network error, a 429, or a 5xx. A 401, 403, or 404 fails.      |
| `--skip-images`                  | off                              | Skip generating or updating talk social cards, and copying speaker photos. Wins over `--force-images`. |
| `--force-images`                 | off                              | Regenerate every existing talk's social card, even when nothing changed. Ignored with `--skip-images`. |
| `--no-avatars`                   | off                              | Skip downloading speaker avatars, both for the social cards and for our own copies.                    |
| `--use-cache` / `--no-use-cache` | `PICKLE_PRETALX_TALKS` setting   | Cache fetched submissions on disk for faster repeated local runs (dev only).                           |
| `--image-format`                 | `webp` (choices: `webp`, `jpeg`) | Output format for generated talk images.                                                               |

The `--detect-only` mode and the default mutation mode are opposites: the former records intent, the
latter applies it. See the [modes table](pretalx-sync.md#modes) for the full behavior matrix.

### Required configuration

- `PRETALX_API_TOKEN` must be set (or passed via `--api-token`). Required.
- `DEFAULT_EVENT` is used as the fallback event slug when `--event-slug` is omitted, and by the
    admin "Check Pretalx now" button.

### Dry-run support

Yes. `--dry-run` logs every create/update/delete it would perform and never writes to the database.
`--detect-only` is a separate safe mode that does write `PendingPretalxChange` audit rows but leaves
the live `Talk` / `Speaker` / `Room` graph untouched.

### Example invocations

=== "First import of a new event"

    ```bash
    uv run python manage.py import_pretalx_talks \
      --pretalx-event-url https://pretalx.com/pyconde-pydata-2026/ \
      --event-slug pyconde-pydata-2026 \
      --event-name "PyCon DE & PyData 2026"
    ```

=== "Dry run against the default event"

    ```bash
    uv run python manage.py import_pretalx_talks --dry-run
    ```

=== "Detect changes for admin review"

    ```bash
    uv run python manage.py import_pretalx_talks \
      --detect-only --event-slug pyconde-pydata-2026
    ```

=== "Refresh social cards after a template change"

    ```bash
    uv run python manage.py import_pretalx_talks --force-images
    ```

## `sync_speaker_photos`

Keeps the copies of the speaker photos on this server up to date. The pages show these copies. They
use the photo on Pretalx only while there is no copy that matches the speaker's current link.

### Purpose

- Ask Pretalx for the current photo link of every speaker, and save the links that changed.
- Download the photos that are new or changed, and store them as small WebP files without camera
    data under `media/speaker_photos/`.
- Remove our copy when a speaker removed the photo from Pretalx.
- Redraw the social cards that show a changed photo.

`import_pretalx_talks` also copies the photos of the speakers it imports. Use this command to pick
up a new photo without a full import, and always for a past event: a speaker is one row for all
events, so the import of an old event replaces the biography with the old one. This command changes
nothing but photos. For a speaker of several events, only the newest event decides.

A copy stays when a download fails, so the photos of past events survive when Pretalx deletes its
files.

### Usage

```bash
uv run python manage.py sync_speaker_photos
```

### Flags

| Flag           | Default                        | What it does                                                           |
| -------------- | ------------------------------ | ---------------------------------------------------------------------- |
| `--event-slug` | every event with a Pretalx URL | Only the speakers of this event.                                       |
| `--no-refresh` | off                            | Do not ask Pretalx for new links. Copy the photos behind the old ones. |
| `--force`      | off                            | Download every photo again, for a picture that changed under its link. |
| `--dry-run`    | off                            | Report how many links would change. Saves and downloads nothing.       |

### Required configuration

`PRETALX_API_TOKEN`, except with `--no-refresh`. The events need a Pretalx URL.

### Dry-run support

Yes. `--dry-run` asks Pretalx for the links and prints how many would change for each event.

### Scheduling

A changed photo is rare, so once a week is enough. The command exits non-zero when an event could
not be refreshed or a photo could not be copied, and then does the rest all the same.

## `clear_hidden_cards`

Deletes the generated social cards of hidden talks and of talks in hidden or inactive events. The
web server hands out a card to anyone who knows its address, so run the command after you hide or
deactivate an event. Hiding or deleting a single talk in the admin deletes its card at once.

It also deletes card files that no talk uses any more, for example of talks that were deleted before
December 2026. A file younger than an hour stays, because a running import may be about to use it.

An image that someone uploaded is kept, and the command prints its name. The next import with images
draws a new card, under an address that nobody can guess.

```bash
uv run python manage.py clear_hidden_cards --dry-run
```

| Flag           | Default     | What it does                                                        |
| -------------- | ----------- | ------------------------------------------------------------------- |
| `--event-slug` | every event | Only the talks and the card folder of this event.                   |
| `--dry-run`    | off         | Report how many images and unused files there are. Deletes nothing. |

Cards drawn before December 2026 have names that can be guessed. Run the command once after the
update.

## `import_livestream_urls`

Imports per-room livestream (Vimeo embed) sessions from a Google Sheet that lists each room's stream
windows. Each row becomes a `Streaming` record tied to a `Room`. The talk dashboard uses these to
show "watch live" links during the session window.

### Purpose

- Read a published Google Sheet (downloaded as xlsx) of room streaming windows.
- Keep only Vimeo rows that have an embed link and a valid start and end time.
- Replace the target event's existing `Streaming` rows with the ones from the sheet. A transcription
    link set in the admin moves on to the session that replaces the old one in the same room and
    time. A link that no session takes over is printed.

### Usage

```bash
uv run python manage.py import_livestream_urls \
  --livestreams-sheet-id SHEET_ID \
  --livestreams-worksheet-name Sheet1
```

The sheet is fetched first, then the import runs inside a single database transaction, so a failure
rolls back cleanly and the download does not hold a transaction open while it runs.

!!! warning "This replaces, it does not merge"

    The import deletes existing streamings before inserting the new ones. With `--event-slug` set (the
    default, from `DEFAULT_EVENT`), only that event's streamings are wiped, so importing one event's
    sheet cannot clear another event's livestreams. With no slug at all (and `DEFAULT_EVENT` unset), the
    delete is global. A slug that does not resolve to an existing event is treated as an operator error
    and aborts the run rather than silently widening the delete.

    A sheet that yields no usable rows also aborts the run, with nothing changed, when the target
    already has streamings. Pass `--allow-empty` to clear them on purpose. The Vimeo column matches
    without regard to case or surrounding spaces.

### Flags

| Flag                           | Default                              | What it does                                                                                                |
| ------------------------------ | ------------------------------------ | ----------------------------------------------------------------------------------------------------------- |
| `--livestreams-sheet-id`       | `LIVESTREAMS_SHEET_ID` setting       | Google Sheets ID for the livestreams sheet.                                                                 |
| `--livestreams-worksheet-name` | `LIVESTREAMS_WORKSHEET_NAME` setting | Name of the worksheet within the sheet.                                                                     |
| `--event-slug`                 | `DEFAULT_EVENT` setting              | Scope rooms and replaced streamings to this event. Required when a room name exists in more than one event. |
| `--dry-run`                    | off                                  | Report what would be imported without touching the database.                                                |
| `--allow-empty`                | off                                  | Let a sheet with no usable rows delete every existing streaming session. Without it, the import stops.      |

### Required configuration

- `LIVESTREAMS_SHEET_ID` and `LIVESTREAMS_WORKSHEET_NAME` (or the matching flags). The sheet must be
    published / shared so the xlsx export URL is reachable without authentication.
- The rooms named in the sheet must already exist in the target event. A row whose room is not found
    is skipped with a warning, not created. Rooms are normally created by `import_pretalx_talks`, so
    run that first.

### Dry-run support

Yes. `--dry-run` prints each row it would process (matched room, start, end) and a count of rows it
would skip. No streamings are deleted or created.

### Expected sheet columns

The cleaner keeps rows where `Vimeo / Restream` equals `Vimeo` and the `Embed Link` is non-empty,
then uses these columns:

- `Room` - matched against an existing `Room.name` (scoped to the event when one is given).
    Surrounding whitespace is trimmed, and a blank cell drops its row with a warning rather than
    aborting the whole import.
- `Start Time` and `End Time` - read as `Europe/Berlin` local time. Use real date cells, or text
    such as `2026-04-14 09:00` or `14.04.2026 09:00` (day first). A row with a blank cell or any
    other text, such as `04/14/2026`, is dropped with a warning. A row whose end is not after its
    start is skipped with a warning too.
- `Embed Link` - stored as the streaming's video link. A row whose link is longer than 200
    characters or not on YouTube or Vimeo is skipped with a warning.

### Example invocations

=== "Import the default event's streams"

    ```bash
    uv run python manage.py import_livestream_urls \
      --livestreams-sheet-id 1AbC...XyZ \
      --livestreams-worksheet-name "Streams"
    ```

=== "Preview without writing"

    ```bash
    uv run python manage.py import_livestream_urls --dry-run
    ```

=== "Scope to a specific event"

    ```bash
    uv run python manage.py import_livestream_urls \
      --event-slug pyconde-pydata-2026
    ```

## `update_video_links`

Backfills recorded-video links onto talks once the conference recordings are uploaded to Vimeo. It
fetches every video in the configured Vimeo project folders and matches each one to a talk by its
Pretalx code.

### Purpose

- List all videos in one or more Vimeo project folders (paginated, 100 per page).
- Match each video to a talk of one event. The match assumes the video name starts with the Pretalx
    code, followed by a `-` separator and the title (`{pretalx_code}-{title}`).
- Set the matched talk's `video_link` to the Vimeo player embed URL and reset `video_start_time` to
    `0`. A talk that already has a different link keeps it unless `--overwrite` is passed.

### Usage

```bash
uv run python manage.py update_video_links \
  --vimeo-access-token TOKEN \
  --vimeo-project-ids 123,456 \
  --event-slug pyconde-pydata-2026
```

The Vimeo folders are listed first, then the talk updates run inside a single transaction, so the
paginated API walk does not hold a transaction open while it runs.

!!! note "Matching is exact on the Pretalx code"

    The Pretalx code is parsed from the part of the video name before the first `-`. A candidate talk is
    only updated when its `pretalx_code` matches that prefix exactly, so a short code does not clobber a
    talk whose code merely starts with the same characters. When more than one talk matches a code, the
    command skips it with a warning rather than overwriting an arbitrary one. Only talks of the
    `--event-slug` event are candidates, so a code that also exists in another year's Pretalx does not
    count as a second match.

!!! note "Links already on a talk are kept"

    A link may have been set by hand, for example to a better cut or a YouTube upload, so a talk that
    already has a different `video_link` is left alone and reported as kept. Pass `--overwrite` to
    replace those links with the Vimeo ones. A talk that already points at the same video is not written
    again. A video that has no embed URL yet is skipped with a warning.

### Flags

| Flag                   | Default                      | What it does                                              |
| ---------------------- | ---------------------------- | --------------------------------------------------------- |
| `--vimeo-access-token` | `VIMEO_ACCESS_TOKEN` setting | Vimeo access token.                                       |
| `--vimeo-project-ids`  | `VIMEO_PROJECT_IDS` setting  | Comma-separated list of Vimeo project IDs.                |
| `--event-slug`         | `DEFAULT_EVENT` setting      | Only match talks of this event. `''` matches every event. |
| `--overwrite`          | off                          | Replace video links that are already set.                 |
| `--dry-run`            | off                          | Fetch and count videos without updating any talk.         |

### Required configuration

- `VIMEO_ACCESS_TOKEN` (or `--vimeo-access-token`).
- `VIMEO_PROJECT_IDS` (or `--vimeo-project-ids`) listing the project folders that hold the talk
    recordings.

### Dry-run support

Yes. `--dry-run` fetches the videos and reports how many it found, but does not update any talk.

### Example invocations

=== "Update from configured projects"

    ```bash
    uv run python manage.py update_video_links \
      --vimeo-access-token "$VIMEO_ACCESS_TOKEN" \
      --vimeo-project-ids 123,456
    ```

=== "Replace links set earlier"

    ```bash
    uv run python manage.py update_video_links --event-slug pyconde-pydata-2026 --overwrite
    ```

=== "Preview the fetch"

    ```bash
    uv run python manage.py update_video_links --dry-run
    ```

## `update_youtube_links`

Backfills recorded-video links from a local JSON file mapping Pretalx codes to YouTube video IDs.
This is the YouTube counterpart of [`update_video_links`](#update_video_links): same destination
(`Talk.video_link`), but the source is a file you keep next to the upload spreadsheet instead of a
video-platform API.

The file is a flat JSON object, one entry per talk:

<!-- cspell:ignore KFPNUA LVRLSU -->

```json
{
  "KFPNUA": "Z7Xlj2eG8sc",
  "LVRLSU": "08z826ZYvKI"
}
```

### Purpose

- Match each Pretalx code in the map to a talk through `Talk.pretalx_code`, the last path segment of
    `pretalx_link`. Upper and lower case do not matter.
- Set the matched talk's `video_link` to `https://youtu.be/<id>` and reset `video_start_time` to
    `0`, since a per-talk upload already starts at the talk.
- Report every code that matched no talk, matched more than one, or carried an unusable video ID,
    plus the talks still without a recording that the map does not cover.

### Usage

```bash
uv run python manage.py update_youtube_links PyConDE_2026-Pretalx_YouTube_map.json
```

Runs inside a single transaction.

!!! info "The stored form is not the rendered form"

    Talks keep the short `https://youtu.be/<id>` URL. `Talk.get_video_link()` converts it to
    `https://www.youtube.com/embed/<id>` on the way to the template, because YouTube serves every other
    path with `X-Frame-Options: SAMEORIGIN` and refuses to be framed. Nothing has to be normalized on
    the way in, and rows that already hold a short link are fixed on read.

!!! note "Re-running is a no-op"

    A talk whose link already points at the mapped video is counted as unchanged and not written again,
    whatever URL form it is stored in (`youtu.be/<id>`, `/embed/<id>`, or `watch?v=<id>`). A link
    pointing somewhere else, such as a Vimeo rough cut, is replaced. Use `--skip-existing` to keep
    whatever is already there.

### Flags

| Flag              | Default                 | What it does                                                     |
| ----------------- | ----------------------- | ---------------------------------------------------------------- |
| `json_file`       | required (positional)   | Path to the JSON map of Pretalx codes to YouTube IDs.            |
| `--event-slug`    | `DEFAULT_EVENT` setting | Only update talks of this event. Pass `''` to match every event. |
| `--skip-existing` | off                     | Leave talks that already have a video link untouched.            |
| `--dry-run`       | off                     | Report what would change without writing.                        |

### Required configuration

None. The map is a local file and no API token is involved.

### Dry-run support

Yes. `--dry-run` prints the same per-talk lines and summary as a real run, but writes nothing.

### Example invocations

=== "Preview against the configured event"

    ```bash
    uv run python manage.py update_youtube_links map.json --dry-run
    ```

=== "Only fill talks that have no recording yet"

    ```bash
    uv run python manage.py update_youtube_links map.json --skip-existing
    ```

## `generate_fake_talks`

Generates realistic fake talks, speakers, rooms, and streaming sessions for local development and
testing. It is run automatically by the dev setup script when `GEN_FAKE_DATA=true`. The generated
schedule deliberately includes a finished talk, a talk happening right now, and an upcoming talk so
the dashboard's time-based states are easy to see.

### Purpose

- Build an event (a synthetic `fake-event` when no `--event-slug` is given) with rooms in three
    categories: plenary, talks, and tutorials.
- Create streaming sessions across the conference days, guaranteeing at least one session covers the
    current moment.
- Generate a pool of speakers and assign 1-3 of them to each talk.
- Create talks at conflict-free time slots with plausible titles, tracks, durations, and optional
    Slido/video links.
- Create volunteers (`volunteer1@example.com` and so on) who are staff for the event. Add the
    "Timekeeper" and "A/V" talk roles, and three stations with three-hour shifts: "Reception"
    ("Questions"), "Badge control" ("Badge check"), and "T-shirt desk" ("T-shirts"). Let most
    volunteers give free time and levels for places and roles, and now and then ask for a few spots
    at the same time, in order, or plan to sit in an audience. The event is then ready for the
    staffing grid and the automatic allocation.

### Usage

```bash
uv run python manage.py generate_fake_talks
```

With no flags it creates 100 talks over 3 days starting yesterday, scoped to `DEFAULT_EVENT` (or the
synthetic `fake-event` when that setting is empty).

### Flags

| Flag                 | Default                                               | What it does                                                                                        |
| -------------------- | ----------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `--count`            | `100`                                                 | Number of talks to generate.                                                                        |
| `--date`             | yesterday (`YYYY-MM-DD`)                              | Base conference date. The first day starts at 09:00 local time.                                     |
| `--seed`             | `None`                                                | Optional integer seed for deterministic data generation.                                            |
| `--clear-existing`   | off                                                   | Delete the target event's rooms, talks, streamings, their speakers, and unused fake speakers.       |
| `--force`            | off                                                   | Run even though `DEBUG` is off. Only for a staging database you mean to fill.                       |
| `--talk-video-prob`  | `0.3`                                                 | Probability `[0-1]` a talk gets a custom `video_link` when its room has streaming.                  |
| `--slido-prob`       | `0.3`                                                 | Probability `[0-1]` a talk gets a custom `slido_link`.                                              |
| `--video-start-prob` | `0.1`                                                 | Probability `[0-1]` a talk gets a custom `video_start_time` offset in seconds.                      |
| `--days`             | `3`                                                   | Number of conference days to generate.                                                              |
| `--tracks`           | built-in track list                                   | Comma-separated list of tracks.                                                                     |
| `--rooms-plenary`    | `Spectrum`                                            | Comma-separated list of plenary (keynote) rooms.                                                    |
| `--rooms-talks`      | `Titanium,Helium,Platinum,Europium,Hassium,Palladium` | Comma-separated list of talk rooms.                                                                 |
| `--rooms-tutorials`  | `Ferrum,Dynamicum`                                    | Comma-separated list of tutorial rooms.                                                             |
| `--volunteers`       | `20`                                                  | Number of volunteers to create for the [staffing](../features/staffing.md) pages. `0` creates none. |
| `--event-slug`       | `DEFAULT_EVENT` setting                               | Event slug to associate generated data with. Falls back to `fake-event`.                            |
| `--event-name`       | `""`                                                  | Human-readable name used when creating a new `Event`.                                               |

The built-in default track list is: MLOps & DevOps, Security, Django & Web, Natural Language
Processing, Machine Learning, Data Handling & Engineering, Computer Vision, and Programming &
Software Engineering.

### Required configuration

None. The command needs no API tokens or external services. It only depends on the `faker` package,
which is part of the project dependencies.

### Dry-run support

No. This command does not have a `--dry-run` flag because it only writes to a local development
database. Use `--clear-existing` to start from a clean slate, and `--seed` for reproducible runs.

The command stops when `DEBUG` is off, unless you pass `--force`. Every delete it makes, including
the streamings it replaces on each run, is limited to the target event. The one exception is a fake
speaker without any talk, which has no event: `--clear-existing` deletes those too. The command runs
in one transaction, so a failed run changes nothing.

### Example invocations

=== "Default dataset"

    ```bash
    uv run python manage.py generate_fake_talks
    ```

=== "Reproducible small dataset"

    ```bash
    uv run python manage.py generate_fake_talks --count 20 --seed 42 --clear-existing
    ```

=== "Custom dates and rooms"

    ```bash
    uv run python manage.py generate_fake_talks \
      --date 2026-04-22 --days 4 \
      --rooms-talks "Room A,Room B,Room C"
    ```

=== "Scope to a named event"

    ```bash
    uv run python manage.py generate_fake_talks \
      --event-slug demo-2026 --event-name "Demo 2026"
    ```

## `allocate_staff`

Plans the staffing of one event from what its volunteers declared. It does the same as the
[allocation page](../features/staffing.md#the-automatic-allocation).

### Purpose

- Compute a plan for the open staff slots of an event.
- Optionally restrict the run to a single day (`--date`) or room (`--room`) while keeping other days
    or rooms fixed.
- Store the plan as a preview that a superuser can open and apply on the allocation page.
- With `--apply`, assign the plan at once, and email the volunteers whose duties changed.

### Usage

```bash
uv run python manage.py allocate_staff --event <slug>
```

The command prints how many open spots the plan fills, what it adds and removes, and how many roles
stay short.

### Flags

| Flag       | Default  | What it does                                                                        |
| ---------- | -------- | ----------------------------------------------------------------------------------- |
| `--event`  | required | Slug of the event to plan.                                                          |
| `--mode`   | `full`   | `full` replaces unlocked automatic assignments. `fill_gaps` keeps every assignment. |
| `--effort` | `normal` | `quick`, `normal`, or `thorough`: how long to search for a better plan.             |
| `--date`   | none     | Limit the run to one day (`YYYY-MM-DD`); other days stay fixed.                     |
| `--room`   | none     | Limit the run to one room name; other rooms stay fixed.                             |
| `--apply`  | off      | Assign the plan at once. Without it, the plan is stored as a preview.               |

### Required configuration

None. `STAFFING_SOLVER_WORKERS` sets the number of parallel workers of the solver.

### Dry-run support

The default is the dry run. Without `--apply`, the command assigns nothing.

### Example invocations

=== "Preview"

    ```bash
    uv run python manage.py allocate_staff --event pyconde-2026
    ```

=== "Plan one day and apply"

    ```bash
    uv run python manage.py allocate_staff \
      --event pyconde-2026 --date 2026-04-15 --mode fill_gaps --apply
    ```

## `send_staffing_reminders`

Sends pre-duty reminder emails to assigned volunteers whose talk or shift starts soon. Intended for
a host cron job (for example, every 5 minutes). Safe to run repeatedly: each assignment is stamped
with `reminder_sent_at` when claimed so volunteers receive at most one reminder per duty.

The command also tells volunteers whose duties are new or changed since they were last told, once
their duties stayed the same for 10 minutes. See
[Emails about new and changed duties](../features/staffing.md#emails-about-new-and-changed-duties).

### Usage

```bash
uv run python manage.py send_staffing_reminders
```

### Flags

| Flag        | Default | What it does                                                       |
| ----------- | ------- | ------------------------------------------------------------------ |
| `--event`   | all     | Limit the emails to one active event by slug.                      |
| `--dry-run` | off     | Count the emails that are due without sending or storing anything. |

### Example invocations

=== "Preview due reminders"

    ```bash
    uv run python manage.py send_staffing_reminders --dry-run
    ```

=== "Send reminders for one event"

    ```bash
    uv run python manage.py send_staffing_reminders --event pyconde-pydata-2026
    ```

## `createuser`

Creates a regular passwordless `CustomUser` account from the command line. Useful for scripting test
accounts or bootstrapping an attendee without opening Django Admin.

### Usage

```bash
uv run python manage.py createuser --email attendee@example.com
```

### Flags

| Flag      | Default  | What it does                               |
| --------- | -------- | ------------------------------------------ |
| `--email` | required | Email address for the new regular account. |

## See also

- [Pretalx sync](pretalx-sync.md) for the full importer operator manual.
- Command sources live under `talks/management/commands/`, `staffing/management/commands/`, and
    `users/management/commands/`.
