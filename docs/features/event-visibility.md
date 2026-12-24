---
icon: lucide/eye
---

# Event visibility and public access

An event changes audience over its lifecycle. Before and during the conference, ticket holders watch
the live streams and recordings. Months later, organizers publish recordings publicly on YouTube.

`Event.visibility` and `Event.qa_mode` control these stages directly from Django Admin with no code
deploy.

Source:
[`events/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/events/models.py),
[`talks/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/models.py).

## Visibility states

| State           | Anonymous visitor sees                | Recordings          |
| --------------- | ------------------------------------- | ------------------- |
| `HIDDEN`        | Nothing                               | Ticket holders only |
| `SCHEDULE_ONLY` | Titles, abstracts, speakers, schedule | Ticket holders only |
| `PUBLIC`        | Everything                            | Anyone              |

The name and slug of every active event are public, also for `HIDDEN`: the sign-in page lists them
so that ticket holders can choose their event. Keep an event inactive until its name may be known.

Every new event starts as `HIDDEN`. Opening an event to anonymous visitors is always an explicit
admin choice. Most events move from `HIDDEN` during planning, to `SCHEDULE_ONLY` when the program
publishes, and finally to `PUBLIC` once recordings go public.

### Listing access

`TalkQuerySet.accessible_to(user)` decides which talks a user can list. Superusers see all talks.
Every other visitor sees talks on active events where at least one condition holds:

- The user holds membership in `event` through `user.events`.
- The user works for the event, as a volunteer, Q&A moderator, or talk editor.
- The event visibility is `SCHEDULE_ONLY` or `PUBLIC`.

Setting `Event.is_active` to `False` removes the event from every non-superuser view, including
direct links for ticket holders. Superusers still see inactive events so they can maintain them.

Logging in alone does not unlock a hidden event. An authenticated user without access to a hidden
event sees the same public talk set as an anonymous visitor.

### Video gate

Listing a talk and playing its video are separate checks. Because video embeds render raw YouTube
and Vimeo URLs inside an iframe, withholding a recording means omitting the URL from the response.

The video gate defaults to closed on every `Talk` instance. Each view must unlock playback through
`allow_videos_for` (single talk) or `TalkQuerySet.with_video_access(user)` (lists and schedule). If
a view forgets to call the helper, the player stays hidden instead of leaking a private URL.

`Talk.has_recording()` reports whether a recording exists without inspecting the viewer. Dashboard
counters and admin columns use it so aggregate totals stay consistent.

### Hide a single talk

Set `Talk.hide` to `True` in Django Admin to hide an embargoed or cancelled talk from everyone
except superusers. `Talk.hide` overrides every event visibility level and hides the talk from ticket
holders as well.

## Open registration and access grants

When an event is `PUBLIC`, the login view skips the ticket-validation API and allows any valid email
address to register. Deactivated accounts remain blocked because the `is_active` check runs before
the visibility check.

`EventAccessGrant` records how each user received access to an event: `ticket`, `open_registration`,
`discord_role`, or `transfer`. Every login path writes both `user.events` and an `EventAccessGrant`
row through `grant_event_access`.

This audit trail matters if you later switch a public event back to `HIDDEN` or `SCHEDULE_ONLY`. You
can inspect read-only grants in Django Admin under How event access was granted to distinguish
open-registration accounts from verified ticket holders. Existing grants keep their original source,
and memberships with no grant row were added manually in Django Admin.

Because open registration accepts unauthenticated requests, `request_login_code` enforces a per-IP
rate limit (`LOGIN_CODE_IP_RATE_LIMIT`) on top of the per-email limit. The IP limit stays loose
because conference venues place many attendees behind one shared NAT (Network Address Translation)
address.

## Features that stay behind login

Q&A, talk ratings, server-synced bookmarks, private notes, and Open Spaces require a login at every
visibility level, including `PUBLIC`. Opening recordings never opens anonymous Q&A posting.

Posting and voting in Q&A require either a ticket for the event or an event set to `PUBLIC`. Reading
a Q&A thread requires only an account and listing access to the talk. Volunteers, Q&A moderators,
and talk editors need no ticket at the events they work for.

Each closed view enforces authentication itself instead of relying only on URL middleware.
`talks/tests/test_access_policy.py` verifies every URL in `talks/urls.py` against a public event so
no endpoint opens by accident.

Two kinds of links to other sites need no login, on purpose:

- The overview of all transcripts (`Event.transcriptions_url`) is in the page footer for everyone,
    also for a hidden event. The transcript of a single talk follows the [video gate](#video-gate).
- Whoever may see a talk also sees its Slido link.

If one of those pages is not for everyone, restrict it on the other site or leave the field blank.

Anonymous visitors can still bookmark talks. Those bookmarks stay in browser `localStorage` and
merge into the user account automatically after login.

## Q&A modes

`Event.qa_mode` controls Q&A independently of event visibility:

| Mode             | New questions      | Existing questions     |
| ---------------- | ------------------ | ---------------------- |
| `OPEN` (default) | Appear immediately | Visible                |
| `MODERATED`      | Held for approval  | Visible                |
| `FROZEN`         | Refused            | Visible, still votable |
| `DISABLED`       | Refused            | Hidden, returns 404    |

`FROZEN` and `DISABLED` also block editing existing questions so users cannot rewrite old questions
to bypass a freeze.

A held (`pending`) question is visible only to its author and to event moderators. Editing a
published question runs the moderation and spam checks again, resets non-author votes, and places
the question back into the queue if `qa_mode` is `MODERATED`. Answering a held question does not
publish it. A moderator must approve it explicitly.

When `qa_mode` is `DISABLED`, even moderators receive HTTP 404 on the Q&A endpoint so background
polling tabs stop fetching data immediately.

## Anti-spam controls

All anti-spam rules hold suspicious questions as `pending` rather than deleting them, so a false
positive causes a short moderation delay instead of data loss.

- Link heuristics in
    [`talks/spam.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/spam.py): a
    single ordinary link never flags. Two or more links, URL shorteners, messaging handles paired
    with contact details, obfuscated domains (`hxxp://`, `spam dot com`), earnings pitches, mixed
    homoglyph scripts, or a link combined with all-caps shouting hold the question for review.
    Dotted Python module names such as `scipy.io` do not trigger link detection. Checks run on both
    create and edit.
- Per-account rate limiting in
    [`utils/ratelimit.py`](https://github.com/PioneersHub/conference-portal/blob/main/utils/ratelimit.py):
    allows 5 questions per talk per 10 minutes and 20 questions per hour overall. Moderators are
    exempt. The counter increments atomically before validation and refunds if the form fails
    validation. Production stores counters in Redis so limits apply across all uvicorn workers.
- Cloudflare Turnstile in
    [`utils/turnstile.py`](https://github.com/PioneersHub/conference-portal/blob/main/utils/turnstile.py):
    optional bot protection enabled when both Turnstile keys are configured. If Cloudflare is
    unreachable, verification fails open so attendees can still submit questions.

## Turn an event public

Follow these steps when conference recordings are ready for public viewing:

1. Import the public recording links with `update_video_links` (Vimeo) or `update_youtube_links`
    (YouTube JSON map).
2. Open the event in Django Admin and set Visibility to `Public`.
3. If no moderators are watching Q&A anymore, set Q&A mode to `Frozen` to keep threads readable or
    to `Moderated` if you still accept new questions.
4. Save the event. Registration opens automatically and recordings play without login.
