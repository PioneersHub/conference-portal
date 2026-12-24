---
icon: lucide/refresh-cw
---

# Pretalx sync

This manual explains how `import_pretalx_talks` pulls talks from Pretalx, when it writes live data,
and how organizers review changes before applying them. The implementation lives in
[`talks/management/commands/_pretalx/`](https://github.com/PioneersHub/conference-portal/blob/main/talks/management/commands/_pretalx).
For the full CLI flag reference, see
[Management commands](management-commands.md#import_pretalx_talks).

## Overview

- `import_pretalx_talks` is idempotent (safe to run twice). A second run on an unchanged Pretalx
    event writes nothing to the database and generates no new social cards.
- Pass `--detect-only` to record diffs in `PendingPretalxChange` without touching live talks.
    Organizers review the queue at `/admin/talks/pendingpretalxchange/` and apply approved rows.
- The Check Pretalx now button on that admin page runs `--detect-only` for `DEFAULT_EVENT` without
    shell access.
- A plain-text email digest goes to `PRETALX_DIGEST_RECIPIENTS` (or `ADMINS`) whenever a detect run
    finds at least one pending change not emailed before.
- A local talk whose submission disappears from Pretalx is never deleted automatically. The importer
    logs a warning and records a `vanished` review row.

## Modes

Pass flags to control how `import_pretalx_talks` writes to the database:

| Flag             | Database behavior                                                |
| ---------------- | ---------------------------------------------------------------- |
| _(default)_      | Full sync: create, update, and delete Talks, Speakers, Rooms     |
| `--dry-run`      | Read-only simulation, logs planned changes without writing       |
| `--detect-only`  | Writes `PendingPretalxChange` rows only, live tables stay intact |
| `--no-update`    | Creates new rows only, never updates or deletes existing rows    |
| `--skip-images`  | Skips social-card image generation                               |
| `--force-images` | Regenerates social cards for unlocked talks even if unchanged    |

Do not combine `--detect-only` with direct mutation flags. If you pass both `--skip-images` and
`--force-images`, `--skip-images` wins.

On PostgreSQL, an advisory lock (`_pretalx/lock.py`) stops two sync jobs from modifying the same
event at the same time. The second job does not wait: it stops at once with an error.

## Change detection

The importer matches each Pretalx submission to the local `Talk` in the same event whose
`pretalx_code` equals the code at the end of `pretalx_link` (`ABC123` in `.../talk/ABC123/`). Only a
link to a Pretalx talk page has a code. Changing a Pretalx base URL or switching from HTTP to HTTPS
updates existing talks in place instead of creating duplicates.

A database constraint allows one talk per code and event, so there is never more than one match.

For each matched talk, the importer compares incoming Pretalx fields against stored fields:

- If all fields and speakers match, the talk counts as unchanged. The importer skips writing to the
    database, leaves `updated_at` alone, and keeps the existing social card.
- If one or more fields or speakers differ, the importer writes only the changed columns with
    `save(update_fields=...)`. Manual edits to unrelated local fields survive.

Each run prints a summary line with counts for created, updated, unchanged, detected, deleted,
skipped, and failed submissions, social cards that failed, and total submissions. A single broken
submission counts as failed without aborting the run. That includes a submission the client cannot
parse. Its talk stays as it is.

The run exits non-zero when a submission or a card failed, so cron monitoring alerts you. An API
failure or bad token stops the run at once, also with a non-zero exit.

### Vanished talks

When a speaker withdraws a talk on Pretalx, the API still returns it with a non-accepted state, and
the importer deletes it together with its generated social card. The one exception is a talk with
"Hide" set: it stays, because the portal is the only place that knows it is hidden, and the importer
logs a warning. For the same reason, a `delete` row found before the talk was hidden cannot be
applied. Delete such a talk by hand if it is cancelled for good. If Pretalx stops returning a
submission completely, someone deleted it or moved it to another event.

The importer never deletes or hides vanished talks automatically. At the end of a full fetch, it
compares local talks that have a `pretalx_link` against returned codes. For each missing code, the
importer logs a warning and creates a `vanished` row in `PendingPretalxChange` (except under
`--dry-run`).

You cannot apply a `vanished` row from the admin action. Inspect the talk, edit or hide or delete it
by hand, and then dismiss the `vanished` row. If the submission returns in a later Pretalx response,
the next run closes the row automatically.

An open `create` row has no local talk yet. If its submission disappears from Pretalx, the same
check closes the row, so nobody can apply it any more.

To prevent false alerts, the vanished check skips runs when:

- The run reads from the local `--use-cache` pickle file instead of the live API.
- Pretalx returns zero submissions (more likely a broken token or URL than an empty conference).
- An unparsable submission had no readable code. One with a readable code counts as still present.

## Event-scoped rooms

Every `Room` belongs to one `Event` (`Room.event`, `on_delete=PROTECT`). Room names are unique per
event, not across the entire database.

The importer matches rooms by Pretalx room id (`Room.pretalx_id`) first and falls back to
`(event, name)` for older rows without an id. It reads the English room name, or another language if
there is no English one. A direct sync settles all rooms before the first talk:

- If a room is renamed on Pretalx with the same id, the importer renames the existing `Room` in
    place. Its streamings, `slido_link`, `capacity`, and talk links stay intact.
- If an older room matches by name, the importer stamps its `pretalx_id` on the first sync.
- If no room matches, the importer creates a new room under the event.
- If a row with a different `pretalx_id` still holds the name, it is another room. The importer logs
    a warning and gives that row a stand-in name such as `Hall (room 12)`. If its name changed on
    Pretalx too, as when two rooms swap names, it gets the new name in the same run.
- If two Pretalx rooms share one name, one of them keeps its stand-in name.

With `--no-update`, existing rooms are not renamed in advance. Only a new talk creates or renames
the room it needs.

In `--detect-only` mode, the importer never writes to `Room`. A room rename appears as a `room` diff
on `PendingPretalxChange` and applies only when an admin approves it.

## Social card regeneration

For an existing talk, the importer regenerates the social card when `--skip-images` is off and at
least one condition holds:

1. The talk fields or attached speakers changed.
2. You passed `--force-images`.
3. An attached speaker changed name or avatar earlier in the same run.
4. The card file is missing, or an active `SocialCardTemplate` (or disk template PNG) is newer than
    the stored card file.

New talks receive a card unless you pass `--skip-images`.

The talk is saved before its card is drawn, so a missing template or font never costs you the talk.

An outdated card does not stay online. When a title, speaker list, speaker name, or avatar changes,
the importer clears the old card in the same transaction, also with `--skip-images`. For a speaker,
that covers all their talks, including those of other events. The next run that draws images for the
event sees the missing card and draws it, as long as the event has a card template.

If `Talk.image_locked` (Keep this image in Django Admin) is set, the importer never replaces that
talk image, even with `--force-images`. Uploading a custom talk image in Django Admin sets the lock
automatically. Clear the lock to resume automatic generation.

## Speaker photos

The pages show our own copy of each speaker photo and use the link to Pretalx only as a fallback.
Pretalx deletes the old file when it replaces a photo, so without a copy the pages of a past event
lose their photos over time.

A direct import copies the photos of its speakers, unless `--skip-images` or `--no-avatars` is set.
Applying a pending change does not: until the next sync, the page shows the new photo from Pretalx.
To update photos alone, or for a past event, run
[`sync_speaker_photos`](management-commands.md#sync_speaker_photos).

## Detect-and-review workflow

Run `import_pretalx_talks --detect-only` on a schedule to inspect Pretalx changes before they touch
live pages. Neither `--detect-only` nor `--dry-run` generates social cards or downloads speaker
avatars, which keeps web-triggered checks fast.

```mermaid
flowchart LR
    A[Pretalx API] -->|import_pretalx_talks --detect-only| B[PendingPretalxChange rows]
    B --> C{Admin reviews queue}
    C -->|Apply selected| D[Live Talks / Speakers / Rooms]
    C -->|Dismiss selected| E[Closed audit trail]
    B -->|New unsent row| F[Email digest]
```

### Pending change rules

Each `PendingPretalxChange` row stores `event`, `pretalx_code`, `kind` (`create`, `update`,
`delete`, or `vanished`), `field_diffs`, `speaker_diffs`, and a self-contained `pretalx_payload`
snapshot so applying does not query Pretalx again.

A partial unique constraint allows at most one open row per `(event, pretalx_code)`. Re-running
detect on an unchanged diff updates `last_detected_at` on the open row instead of creating a
duplicate.

The content of a row never changes. If a later run finds something else for the same submission, it
closes the open row (`dismissed_by = None`) and creates a new one. So a click on an admin page that
was opened before that run applies nothing. Reload the list and review the new row.

If an admin dismisses a row, the importer records `dismissed_by_admin = True` and ignores the exact
same diff on later runs. If Pretalx changes the diff, or if the local talk comes back in sync
(`resynced_at`) and diverges again later, the importer opens a new row.

If a direct import or manual edit brings a talk back into sync while a pending row is open, the next
run dismisses that obsolete row automatically with `dismissed_by = None`.

### Review in Django Admin

Open `/admin/talks/pendingpretalxchange/` to triage pending rows:

1. Filter by status, kind, or event in the sidebar.
2. Select rows to apply and choose Apply selected pending Pretalx changes. Each update runs inside a
    transaction and writes only fields listed in `field_diffs`. If someone edited one of these
    fields after the detection, applying is refused. Check Pretalx again and review the refreshed
    row.
3. Select rows to ignore and choose Dismiss selected pending Pretalx changes.
4. Select Check Pretalx now at the top right to run `--detect-only` synchronously for
    `DEFAULT_EVENT`. Expect the browser request to wait 10 to 30 seconds for a large schedule.

### Email digest

At the end of a `--detect-only` run (or a direct run that detects a vanished talk), the importer
sends one plain-text digest email when at least one pending row has `notified_at = None`. New rows
carry a `[NEW]` prefix, and the message ends with a link to the admin queue.

Each row records `notified_at` after a successful send so repeated cron runs do not spam inboxes. If
sending fails, `notified_at` stays empty and the next run retries.

Configure recipients with `PRETALX_DIGEST_RECIPIENTS`:

- Leave empty to send to Django's `ADMINS` list (`ADMIN_NAMES` and `ADMIN_EMAILS`).
- Set a comma-separated list of email addresses to target specific recipients.
- Set `-` (a single hyphen) to disable digest emails completely.

## Scheduling periodic checks

Run `--detect-only` from cron or a systemd timer every 10 minutes:

```cron
*/10 * * * * cd /srv/conference-portal && /srv/conference-portal/.venv/bin/python manage.py \
    import_pretalx_talks --detect-only --event-slug=pyconde-pydata-2026 >> logs/detect.log 2>&1
```

Call the virtual environment's `python` binary directly so the job loads project dependencies
without activating a shell. Redirect stdout and stderr to a log file under `logs/`.

If you want automatic live updates later, add a slower cron job without `--detect-only`. Both jobs
can run on the same host safely because `_pretalx/lock.py` allows one run per event at a time. Start
them at different minutes: a job that finds the lock taken exits with an error.

## Configuration reference

Set these environment variables in `django-vars.env` or `docker/.env`:

- `PRETALX_API_TOKEN`: required Pretalx API bearer token.
- `PRETALX_API_HOSTS`: hosts that may receive the token, `pretalx.com` by default. Add the host of
    your own Pretalx server, or the import stops with an error that names this setting.
- `DEFAULT_EVENT`: default event slug used when `--event-slug` is omitted and by Check Pretalx now.
- `PRETALX_DIGEST_RECIPIENTS`: digest email recipient list, empty for `ADMINS`, or `-` to disable.
- `ADMIN_NAMES` and `ADMIN_EMAILS`: populate Django `ADMINS` for default digest delivery.
- `PICKLE_PRETALX_TALKS`: enables `--use-cache` disk caching in local development only.

## Architecture pointers

The importer modules live in
[`talks/management/commands/_pretalx/`](https://github.com/PioneersHub/conference-portal/blob/main/talks/management/commands/_pretalx):

| Module              | Responsibility                                                |
| ------------------- | ------------------------------------------------------------- |
| `client.py`         | `PretalxClient` (`httpx2`), rate throttling, and retries      |
| `pretalx_models.py` | Typed Pydantic schemas for Pretalx API responses              |
| `context.py`        | Frozen `ImportContext` passed across pipeline steps           |
| `events.py`         | Resolve or create `Event` and sync its name from Pretalx      |
| `mixins.py`         | Command loop plumbing and mode banners                        |
| `submission.py`     | Flatten a Pretalx `Submission` into `SubmissionData`          |
| `rooms.py`          | Event-scoped room lookup, creation, and renames               |
| `speakers.py`       | Speaker upsert returning the set of visually changed speakers |
| `talks.py`          | `create_talk`, `update_talk`, and field diffing               |
| `images.py`         | Social-card generation and template freshness checks          |
| `lock.py`           | Advisory lock stopping concurrent syncs for one event         |
| `avatars.py`        | Bounded avatar downloads and disk cache                       |
| `photos.py`         | Our own copies of the speaker photos, shown on the pages      |
| `pending.py`        | Build diffs and upsert `PendingPretalxChange` rows            |
| `apply.py`          | Apply approved pending rows onto live talks                   |
| `digest.py`         | Build and send the plain-text digest email                    |
| `types.py`          | Shared verbosity levels and typed sync result structures      |
| `vanished.py`       | Detect local talks missing from a full Pretalx response       |
| `validation.py`     | Input validation helpers for fetched submission data          |

Admin actions and the Check Pretalx now view live in
[`talks/admin_pretalx.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/admin_pretalx.py)
and
[`templates/admin/talks/pendingpretalxchange/change_list.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/admin/talks/pendingpretalxchange/change_list.html).
