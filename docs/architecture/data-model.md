---
icon: lucide/database
---

# Data model

This page is a reference for the database models. It covers each model's purpose, its meaningful
fields, its relationships, and the constraints that the database enforces. Field names match the
source exactly; the model files are linked from each section.

Everything is scoped to an [`Event`](#event). Talks, rooms, tickets, and pending Pretalx changes all
point back to an event, and access control filters on it (see the
[multi-event design](index.md#multi-event-design)).

## Entity relationships

```mermaid
erDiagram
    Event ||--o{ Talk : "has"
    Event ||--o{ Room : "has"
    Event ||--o{ Ticket : "sold for"
    Event ||--o{ PendingPretalxChange : "tracks"
    Event }o--o{ CustomUser : "membership"
    Event ||--o{ DiscordRoleRights : "maps roles by"
    CustomUser ||--o{ DiscordRightGrant : "got from Discord"

    Room ||--o{ Talk : "hosts"
    Room ||--o{ Streaming : "streams"

    Talk }o--o{ Speaker : "presented by"
    Person |o--o{ Speaker : "has profiles"
    Talk ||--o{ Rating : "rated by"
    Talk ||--o{ SavedTalk : "bookmarked as"
    Talk ||--o{ Question : "asked about"
    Event ||--o{ StaffRole : "defines"
    StaffRole ||--o{ Assignment : "filled by"
    Talk ||--o{ Assignment : "staffed by"
    CustomUser ||--o{ Assignment : "holds"
    Event ||--o{ VolunteerProfile : "has"
    CustomUser ||--o{ VolunteerProfile : "declares"
    VolunteerProfile ||--o{ Availability : "marks"
    VolunteerProfile ||--o{ PlacePreference : "ranks places"
    VolunteerProfile ||--o{ RolePreference : "ranks roles"
    VolunteerProfile ||--o{ Wish : "wishes"
    VolunteerProfile ||--o{ Ask : "asks"
    CustomUser ||--o{ GivenUp : "gave up"
    CustomUser ||--o{ DutyNotice : "was told"
    Event ||--o{ Station : "has"
    Station ||--o{ Shift : "has"
    Shift ||--o{ Assignment : "staffed by"
    Event ||--o{ AllocationRun : "plans"

    Question ||--o{ QuestionVote : "voted on"
    Question ||--o{ Answer : "answered by"

    CustomUser ||--o{ Rating : "writes"
    CustomUser ||--o{ SavedTalk : "saves"
    CustomUser ||--o{ Ticket : "holds"
    CustomUser ||--o{ Question : "asks"
    CustomUser ||--o{ QuestionVote : "casts"
    CustomUser ||--o{ Answer : "gives"
```

## events app

Source:
[`events/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/events/models.py)

### Event

A single conference event, for example "PyCon DE & PyData 2026". One deployment holds several.

Key fields:

- `name` - unique display name (include the year if relevant).
- `slug` - unique slug used in URLs and to organize per-event assets and media. Not necessarily the
    same as the Pretalx slug.
- `year` - optional, validated to the range 2000-2100.
- `is_active` - whether the event is visible on the site. Inactive events are filtered out of event
    resolution and access checks.
- `visibility` - how much of the event is reachable without logging in: `hidden` (nothing),
    `schedule_only` (programme public, recordings for ticket holders), or `public` (everything). New
    events default to `hidden`. See [Event visibility](../features/event-visibility.md).
- `qa_mode` - whether attendees can post questions and whether new ones appear immediately: `open`
    (the default), `moderated`, `frozen`, or `disabled`.
- `validation_api_url` - external API that confirms a user bought a ticket for this event. Blank
    uses `EMAIL_VALIDATION_API_URL_FALLBACK`; without one, no ticket opens the event. Skipped
    entirely for a `public` event, which accepts any email.
- `recheck_tickets` - ask the ticket API again at each sign-in, and end the access with the ticket.
    Off by default. See
    [Checking tickets again](../getting-started/authentication.md#checking-tickets-again).
- `show_rating_summary` - whether regular users see the average rating and count. The event's
    moderators always see summaries.
- `open_spaces_enabled` - opt-in flag enabling the attendee Open Spaces, BoF, and Lightning Talk
    signup board (`/talks/open-spaces/`) for the event.
- Branding & media fields: `main_website_url`, `imprint_url`, `code_of_conduct_url`,
    `privacy_policy_url`, `venue_url`, `transcriptions_url`, `logo` (uploaded SVG/PNG/WebP),
    `logo_svg_name` (bundled SVG fallback), `icon` (512x512 source icon from which Pillow generates
    favicons and PWA icons in `MEDIA_ROOT`), `theme_color` (6-digit hex), `default_talk_image`,
    `made_by_name`, `made_by_url`.
- `pretalx_url` - the Pretalx event base URL. The properties `pretalx_schedule_url` and
    `pretalx_speakers_url` derive the schedule and speaker pages from it.

Relationships: reverse `talks`, `rooms`, `tickets`, `pending_pretalx_changes`,
`social_card_templates`, `announcements`, `open_space_sessions`, and `users` (many-to-many with
`CustomUser`).

### DiscordRoleRights

What one Discord role may do at one event: `role` is a name from `DISCORD_ROLES`, and `volunteer`,
`moderate`, `edit_talks`, and `manage_staffing` are the rights. Edited on the event's page in the
admin.

### SocialCardTemplate

Per-event background PNG template and optional hex text color palette (`title_color`,
`speaker_color`, `code_color`, `is_active`) uploaded via an inline on `EventAdmin`. Used by
`TalkImageGenerator` before falling back to `MEDIA_ROOT/social_card_templates/<slug>/`.

### Announcement

Short event-scoped banner for live conference updates (`message`, `level` of `info` / `warning` /
`urgent`, optional `link_url`, `link_label`, `starts_at`, `ends_at`, `is_active`). Active in-window
banners are cached in the branding context and invalidated on save or delete.

## talks app

Source:
[`talks/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models.py),
[`models_rating.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models_rating.py),
[`models_qa.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models_qa.py),
[`models_pretalx.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models_pretalx.py)

### Room

A room where talks happen. Rooms are event-scoped, not global.

Key fields: `event` (required, `on_delete=PROTECT`), `name`, `pretalx_id` (the stable Pretalx
`slot.room.id`; null for manually created or legacy rooms), `description`, `capacity`, `slido_link`,
`capacity_status` (`open`, `filling`, `full`), and `capacity_status_updated_at` (live fullness flags
auto-expire back to `open` after 90 minutes via `live_capacity_status`).

!!! info "Room constraints"

    - `uniq_room_event_name`: room names are unique **per event**, not globally. The same name can exist
        under different events.
    - `uniq_room_event_pretalx_id`: at most one room per Pretalx id per event. The constraint is partial
        (`pretalx_id IS NOT NULL`) so legacy and manual rooms with a null id do not collide.

    `Room.resolve_for_event()` is the shared matcher: it looks up `(event, pretalx_id)` first (the key
    that survives a rename on Pretalx), then falls back to `(event, name)` for legacy rows.

### Streaming

A live streaming session bound to a room and a time window.

Key fields: `room` (`on_delete=CASCADE`), `start_time`, `end_time`, `video_link`, and
`transcription_url`.

Constraints and behavior: a check constraint (`streaming_start_before_end`) enforces
`start_time < end_time`, and `clean()` rejects overlapping streamings for the same room. A talk is
matched to the streaming that covers its slot (at least half the talk inside the window, allowing a
one-minute start margin), which is how unrecorded talks fall back to the room's live stream.

### Speaker

A speaker at one event. Somebody who speaks at two events has a row for each.

Key fields: `event` (empty only for a speaker added by hand without one), `name`, `biography`,
`avatar` (URL on Pretalx), `photo` (our own copy, shown while `photo_source` equals `avatar`; see
`Speaker.photo_url`), optional `gender` (text choices) with `gender_self_description`, `pronouns`,
`pretalx_id` (unique per event, the match key for imports), optional `user` (`on_delete=SET_NULL`,
linking a speaker to a portal account so they can post official Q&A answers on their own talks), and
optional `person` (`on_delete=SET_NULL`, see below).

Relationships: many-to-many with `Talk` (reverse `talks`).

### Person

Joins the `Speaker` rows of one human being, one per event. It has no data of its own except
`created_at`: each profile keeps its own name, biography, and photo, and the import goes on updating
it by `event` and `pretalx_id`. The import links the rows of one Pretalx account when it creates a
row, and organizers link the others by hand (see
[Speakers with several profiles](../features/talks.md#speakers-with-several-profiles)). Both go
through `talks/people.py`, which also deletes a person with fewer than two profiles.

### Talk

A conference talk. This is the central model.

Key fields:

- `presentation_type` - one of Keynote, Kids, Lightning, Open Space, Panel, Plenary, Talk, Tutorial.
    Drives the default duration and track.
- `title`, `abstract`, `description`.
- `speakers` - many-to-many with `Speaker`.
- `start_time` - defaults to a `FAR_FUTURE` sentinel (year 2050) for talks not yet scheduled.
    `TalkQuerySet.scheduled()` excludes those.
- `duration` - a `DurationField`; defaults from the presentation type when left blank.
- `end_time` - derived as `start_time + duration` and stored so it can be indexed. Set automatically
    by `apply_derived_defaults()` on every save; never written by hand.
- `room` - foreign key (`on_delete=SET_NULL`); a talk's room must belong to the same event.
- `track` - defaults to "No track", or "Lightning Talks" for lightning talks.
- `external_image_url` and `image` - the uploaded image wins over the external URL; both fall back
    to a per-event placeholder.
- `image_locked` - keeps `image` as it is: the Pretalx import never replaces a locked image with a
    generated social card. Uploading an image in the admin sets it.
- `pretalx_link` - the Pretalx talk page. If the link has the form `<event url>/talk/<CODE>`,
    `save()` stores the submission code in `pretalx_code`. Any other link (a schedule page, say)
    stores no code. A unique constraint allows one talk per code (case-insensitive) and event, so
    overlapping imports cannot create duplicates. Talks without a code are exempt.
- `slido_link`, `video_link` (validated, YouTube links get `enablejsapi=1` appended),
    `transcription_url`, `video_start_time`.
- `event` - required (`on_delete=CASCADE`).
- `session_chair` - deprecated and unused. Staff roles live in the [staffing app](#staffing-app)
    now, and a migration copied every chair there. The column stays for one release as a way back.
- `hide` - hides the talk from everyone except administrators, whatever the event's visibility and
    even for ticket holders. For an embargoed or cancelled session. Enforced in `accessible_to`.
- `created_at`, `updated_at`.

Validation: `clean()` rejects a room from a different event and any talk that overlaps another in
the same room. The model carries a rich set of indexes for the common list and schedule queries (by
start time, room, event, presentation type, and the `hide`/`start_time` and `end_time`
combinations).

`TalkQuerySet` adds the access and aggregation helpers used across views: `accessible_to(user)`,
`scheduled()`, `with_streamings()` (batch-loads the streaming cache to avoid N+1),
`with_video_access(user)` (the same, plus resolving the recording gate), and `with_rating_stats()`
(annotates `average_rating` and `rating_count`).

`accessible_to` is the one gate every talk-facing view goes through. Superusers see everything;
everyone else sees the union of talks on events they hold a ticket for and talks on events that are
not hidden, minus anything with `hide` set. It accepts anonymous users. Whether a *recording* plays
is decided separately, by the video gate described in
[Event visibility](../features/event-visibility.md).

### Rating

A user's 1-to-5 score for a talk, with an optional admin-only comment.

Key fields: `talk` (`on_delete=CASCADE`), `user` (`on_delete=CASCADE`), `score`
(`PositiveSmallIntegerField`), `comment` (free text, max 2000 characters, visible only to admins),
`created_at`, `updated_at`.

!!! info "Rating constraints"

    - `unique_user_talk_rating`: one rating per user per talk. Re-rating updates the existing row.
    - `rating_score_range`: a check constraint enforcing `1 <= score <= 5`.

### SavedTalk

A user's bookmark of a talk.

Key fields: `user` (`on_delete=CASCADE`), `talk` (`on_delete=CASCADE`), `created_at`, `going`. The
`unique_user_saved_talk` constraint keeps one bookmark per `(user, talk)`.

`going` is set by the "Attend" button and means that the user attends the talk while it runs, in the
room or online, or did so. A mark made before the talk is a plan, so do not count it as proof that
somebody was there. A plain bookmark is often a note to watch the recording later, so only talks
with `going` are checked for overlaps and exported to the calendar. Deleting the bookmark deletes
the mark with it.

`SavedTalk.marks_for(user)` returns the ids of the saved talks and of the ones the user attends, in
one query, for fast membership checks in list templates.

### AttendeeCalendarToken

Revocable per-user token (`user` OneToOneField, `token`, `created_at`, `rotated_at`) backing the
signed subscribable iCalendar feed of the talks the user attends
(`/talks/saved/feed/<signed_token>.ics`). Rotating or deleting the row invalidates earlier links
immediately.

### TalkNote

A private per-talk Markdown note owned strictly by one attendee (`user`, `talk`, `content` up to
10,000 characters, `created_at`, `updated_at`), with `unique_user_talk_note` per `(user, talk)`.
Exportable at `/talks/notes/export.md` and preserved on account merge.

### OpenSpaceSession

An attendee-proposed hallway session (`event`, `proposer`, `kind` of `open_space` / `bof` /
`lightning`, `title`, `description`, `room_or_location`, `starts_at`, `interested_users` M2M,
`is_cancelled`, `created_at`) for events with `open_spaces_enabled=True`.

### Question

A question asked about a talk. Part of the live Q&A feature.

Key fields: `talk` (`on_delete=CASCADE`), `content` (max 2000 characters), `user`
(`on_delete=SET_NULL`, nullable so anonymous questions survive a user deletion), `status` (one of
`pending`, `approved`, `answered`, `rejected`; defaults to `approved`), `flag_reason`, `created_at`,
`updated_at`.

`QuestionQuerySet` provides `with_vote_count()`, `sorted_by_votes()`, `pending()`, `approved()`, and
`answered()`. The `display_name` property obfuscates the author's email for the public author line.

The `status` is driven by **moderators**: superusers, and users who have the event in their
`moderated_events`. On the Q&A page they approve, reject, or mark a question answered, which calls
`approve()`, `reject()`, or `mark_as_answered()` to flip `status`. This is how a question becomes
"answered" in normal use, not the [`Answer`](#answer) model below.

A `pending` question is waiting for a moderator, either because the event runs its Q&A in
`moderated` mode or because the spam heuristics caught it. It is visible to its author and to
moderators, nobody else: the author needs to see that the question was received rather than silently
dropped. `flag_reason` records what caught it, and is cleared on approval. See
[Event visibility](../features/event-visibility.md).

### QuestionVote

An upvote on a question.

Key fields: `question` (`on_delete=CASCADE`), `user` (`on_delete=CASCADE`), `created_at`. The
`unique_question_vote` constraint enforces one vote per `(question, user)`.

### Answer

The written text of an answer to a question. Speakers (linked to a portal account via
`Speaker.user`) and event moderators can publish official answers directly on the Q&A and talk
detail pages (`create_answer` at `/talks/questions/<id>/answer/`), and organizers can also manage
answers inline on `QuestionAdmin`.

Key fields: `question` (`on_delete=CASCADE`), `content` (max 2000 characters), `user`
(`on_delete=SET_NULL`), `is_official` (flags a speaker or moderator answer), `created_at`,
`updated_at`.

Saving an answer flips the parent question to `answered` unless it was already `rejected`.

### PendingPretalxChange

A diff the Pretalx importer detected in `--detect-only` mode but has not applied to live data.
Admins review these and apply or dismiss them. See the
[Pretalx sync manual](../reference/pretalx-sync.md) for the workflow.

Key fields:

- `event` (`on_delete=CASCADE`) and `pretalx_code` - the submission this change concerns.
- `talk` - the local talk it targets (`on_delete=SET_NULL`, null for a CREATE).
- `kind` - `create`, `update`, `delete`, or `vanished` (a warning that Pretalx no longer returns the
    talk's submission; it cannot be applied, only dismissed).
- `field_diffs` - per-field `{field: {old, new}}` JSON; empty for create/delete.
- `speaker_diffs` - speaker JSON `{added: [...], removed: [...], updated: [...]}`. `updated` lists
    the speakers on both sides whose name, biography, or avatar changed, with old and new values.
- `pretalx_payload` - a self-contained snapshot of the new values, so applying does not need a fresh
    Pretalx fetch.
- `first_detected_at`, `last_detected_at`, `applied_at`/`applied_by`, `dismissed_at`/`dismissed_by`.
- `dismissed_by_admin` - an admin dismissed the row, rather than the importer closing it. Unlike
    `dismissed_by`, it survives the admin's account being deleted.
- `notified_at` - when the row last went out in the importer's digest email; null until then, and
    reset to null when the diff changes so the next digest reports it again.
- `resynced_at` - when a later run found the talk matching Pretalx again after an admin dismissed
    the row. Until then, detecting the same diff again does not reopen the dismissed row.

!!! info "Pending-change constraint"

    `unique_open_pending_change_per_submission`: at most one **open** (neither applied nor dismissed)
    row per `(event, pretalx_code)`. The constraint is partial
    (`applied_at IS NULL AND dismissed_at IS NULL`). Re-detecting the same diff updates the existing
    open row and bumps `last_detected_at` instead of creating duplicates; a fresh detection after a row
    is applied creates a new open row. After an admin dismissal, only a different diff, or the same diff
    once `resynced_at` is set, creates a new open row.

    A row is "pending" while `is_pending` is true (both timestamps null). `mark_applied()` and
    `mark_dismissed()` stamp the matching timestamp and author.

## staffing app

Source:
[`staffing/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/staffing/models.py).
The feature is described in [Staffing](../features/staffing.md). A talk or a shift is a duty.

### StaffRole

A kind of volunteer job that an event wants covered. A new event gets one talk role, "Session
Chair", from a `post_save` signal.

Key fields: `event` (`on_delete=CASCADE`), `name` (unique per event), `description`, `scope`
(`talks` or `shifts`), `default_slots` (people needed per talk, for talk roles), `importance` (50,
100, or 200 percent), `combinable`, `order`, `is_active`.

### TalkRoleSlots

Overrides, for one talk, how many people a talk role needs. A count of 0 removes the role from the
talk.

Key fields: `talk`, `role` (both `on_delete=CASCADE`, unique together), `slots`.

### Station, Shift, ShiftRoleSlots

A station is a place that is not a talk room, such as the reception: `event`, `name` (unique per
event), `description`, `order`. A shift is a stretch of time at a station: `station`, `start`, `end`
(the end after the start). `ShiftRoleSlots` says how many people one shift needs in one shift role:
`shift`, `role`, `slots`.

### Assignment

One person filling one slot of one role in one duty.

Key fields:

- `talk` or `shift` - exactly one of them is set, which a check constraint enforces.
- `role`, `user` - `on_delete=CASCADE`.
- `slot_index` - the number of the slot. Unique per duty and role, so the database refuses a second
    person in the same slot.
- `source` - `manual` (a manager assigned it), `auto` (the automatic allocation), `taken` (the
    volunteer took the open spot shortly before the start), or `claimed` (a session chair copied
    from before roles existed).
- `locked` - keeps an automatic assignment when the allocation runs again.
- `flag`, `flagged_at` - set when the volunteer no longer has free time for the duty
    (`availability`).
- `run` - the `AllocationRun` that made an automatic assignment.

One person cannot fill two slots of the same role in a duty, but can hold two different roles.

### GivenUp

A spot a volunteer gave up because they cannot make it. Giving up deletes the assignment, so the
slot is free at once; this row is what the managers see of it while the slot stays open. Key fields:
`user`, `talk` or `shift`, `role`, `slot_index`, `reason`, `created_at`.

### VolunteerProfile

What one volunteer declared for one event. Unique per `event` and `user`. Key fields:
`max_minutes_per_day`, `note`, and `submitted_at`, the time of the first declaration, which the
allocation uses to break ties.

### Availability

A stretch of time during which a volunteer is free, wherever it is: `profile`, `start`, `end`.

### PlacePreference and RolePreference

How much a volunteer likes a room or a station (`PlacePreference`: `profile`, `room` or `station`,
`level`), or a role (`RolePreference`: `profile`, `role`, `level`). The levels are 1 favorite, 2
happy to, 3 if needed, and 4 never. A missing row means "happy to".

### Wish

A volunteer's answer for one talk or shift they did not ask for. Unique per profile and duty.

Key fields: `talk` or `shift`; `kind` (`attend` to sit in a talk's audience, `declined` after being
removed from a duty they could not do, or empty); and `level` (the same four levels as above, for
this duty only, or empty to let the level of its place count). No page sets `level` any more, but
stored levels still count until the volunteer removes them. An `attend` row has no level.

### Ask

A volunteer's ask to fill one role in one talk or shift. Unique per profile, duty, and role, so one
talk can be asked for in several roles.

Key fields: `talk` or `shift`, `role`, and `rank`. `rank` orders the volunteer's asks of one day: 1
is the one they want most. The order only decides between asks that overlap, because only one of
those can be granted. The ranks are renumbered after every change, so a day always reads 1, 2, 3.

### StaffingSettings

How one event wants its staffing planned. One optional row per event.

Key fields: `transition_minutes`, `forbid_tight_changes`, `fairness` (50, 100, or 300 percent), and
`take_window_minutes` (how long before a duty starts a volunteer may take an open spot in it; 0
turns that off), `reminder_minutes_before` (0 turns reminders off), and `notify_changes` (whether
volunteers are emailed about new and changed duties).

### DutyNotice

What one volunteer was last told about their duties at one event, one row per event and user.

Key fields:

- `told` - per duty (`talk:12`, `shift:3`), the title, place, times, and roles as JSON. Whatever
    differs from this now is news to the volunteer and goes into the next email.
- `pending`, `pending_since` - their duties at the last look, and since when they are like that. The
    cron job writes once they stayed the same for 10 minutes.
- `sent_at` - when the last email went out.

### AllocationRun

One run of the automatic allocation.

Key fields:

- `event`, `created_by`, `created_at`, `applied_at`.
- `mode` - `full` replaces unlocked automatic assignments, `fill_gaps` keeps everything.
- `status` - `running`, `preview`, `applied`, `discarded`, or `failed`.
- `input_hash` - a fingerprint of everything the plan was computed from. Applying is refused if it
    no longer matches the current state.
- `planned_at` - the moment the plan treated as now. The staleness check rebuilds the problem at
    this moment, so the clock moving on does not change the fingerprint.
- `proposal` - the plan as JSON: what to add, keep, and remove, each naming its duty.
- `report` - the explanations as JSON: open spots, wishes not granted, and loads.

### SwapOffer

Peer-to-peer shift or talk hand-off offer created by an assigned volunteer (`assignment`,
`offered_by`, optional `target_user`, `status` of `open` / `accepted` / `cancelled`, `note`,
`accepted_by`, `created_at`, `resolved_at`).

### VolunteerCalendarToken

Revocable per-volunteer token (`user` OneToOneField, `token`, `created_at`, `rotated_at`) backing
the signed volunteer duties iCalendar feed (`/staffing/calendar/<signed_token>.ics`).

## users app

Source:
[`users/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/models.py)

### CustomUser

An email-based user. There is no username field. Login is passwordless for regular users (emailed
one-time codes); only superusers carry a real password, for emergencies.

Key fields:

- `email` - unique, normalized to lowercase, used as `USERNAME_FIELD`.
- `display_name` - optional public name shown when asking questions; validated.
- `events` - many-to-many with `Event`, listing the events the user may access.
- `staff_events`, `moderated_events`, `edited_events`, `managed_events` - many-to-many with `Event`,
    listing the events where the user is a volunteer, moderates the Q&A, edits the talks, or manages
    the volunteers. `is_staff` plays no part in this. They are separate relations, not a role on a
    `through` model for `events`, because a `through` model disables the admin's `filter_horizontal`
    widget.
- `discord_admin_flags` - which of `is_superuser` and `is_staff` a Discord role switched on, so that
    only those go away with the role.

`save()` enforces the password rule (superusers must have one, regular users must not).
`label(obfuscate=...)` returns the best human-readable name (display name, then full name, then
email), masking the email when used in public contexts. `visible_events()` returns the active events
the user may see.

### Ticket

Links a user to an event by a unique ticket id, recording proof that the user holds a ticket for
that event. The login flow creates it from the ticket id that the validation API returns (see
[Ticket details from the validation API](../getting-started/authentication.md#ticket-details-from-the-validation-api)).

Key fields: `user` (`on_delete=CASCADE`), `event` (`on_delete=CASCADE`), `ticket_id`, `created_at`.
The `unique_ticket_per_event` constraint keeps each ticket id unique within an event.

### DiscordRightGrant

Records a right that came from a Discord role (`user`, `event`, `right`, `created_at`). With it a
right goes away once the role is gone, while one given by hand stays. See
[Rights from Discord roles](../getting-started/authentication.md#rights-from-discord-roles).

### EventAccessGrant

Audit record tracking how a user received access to an event (`user`, `event`, `source` such as
ticket validation, Discord role, admin grant, or account merge transfer, `created_at`).
