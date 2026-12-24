---
icon: lucide/users
description: Staff roles in talks and shifts, volunteer availability, and automatic allocation.
---

# Staffing

Staffing matches conference volunteers to jobs at an event. A staff role is a named job, such as
Session Chair, Timekeeper, or Badge Check. A station is a work area that is not a talk room, such as
Reception or the Info Desk. A duty is one talk or one shift at a station.

Volunteers declare free time, rate places and roles, and ask for open spots on the staffing grid.
Organizers review requests, manage on-site check-in, and run an automatic solver to build a schedule
plan.

Source: the [`staffing/`](https://github.com/PioneersHub/conference-portal/tree/main/staffing) app
and templates in
[`templates/staffing/`](https://github.com/PioneersHub/conference-portal/tree/main/templates/staffing).

## Who can do what

Every staffing page requires a login. A volunteer for an event is a user whose `staff_events` list
contains that event. A manager has the event in `managed_events`: whoever runs the volunteer desk
gets this right for one event and needs no superuser account. Managers and superusers count as
volunteers too. Volunteers do not moderate the [Q&A](questions.md#moderation) by this: that is a
separate right. Deactivated accounts receive no duties. See
[Rights at one event](../getting-started/authentication.md#rights-at-one-event).

Django's `is_staff` flag only opens the admin site. It does not grant volunteer access to any event.
A volunteer who staffs one event sees only that event and gets HTTP 404 for every other event.

| Action                                              | Volunteer | Manager | Superuser |
| --------------------------------------------------- | --------- | ------- | --------- |
| View who staffs each talk and shift                 | Yes       | Yes     | Yes       |
| Declare availability and preferences                | Yes       | Yes     | Yes       |
| Ask for an open spot                                | Yes       | No      | No        |
| Mark a talk to attend                               | Yes       | Yes     | Yes       |
| Give up a spot or offer a peer swap                 | Yes       | Yes     | Yes       |
| Take an open spot shortly before start              | Yes       | Yes     | Yes       |
| Update live room capacity status                    | Yes       | Yes     | Yes       |
| Subscribe to a personal duties calendar feed        | Yes       | Yes     | Yes       |
| Assign a volunteer, clear a spot, or lock a slot    | No        | Yes     | Yes       |
| Use the on-site check-in board                      | No        | Yes     | Yes       |
| Run, apply, or discard an automatic allocation plan | No        | Yes     | Yes       |
| Edit roles, stations, shifts, and configuration     | No        | No      | Yes       |

## Volunteer guide

This section explains how volunteers declare free time, ask for spots, swap duties, and help on
site.

### Declare availability and preferences

Open `/staffing/availability/` for your event. The page saves each change right away.

1. Enter your free time ranges for each day in 24-hour format, such as `08:00` to `13:00`. You can
    also tap a shortcut for the whole day, morning, afternoon, or not this day.
2. If you want a limit, set your maximum duty hours per day under How much can you help?. You can
    add a note for the organizers there.
3. If you care where you help or what you do, open Preferences (optional). Rate each room, station,
    and role as Favorite, Happy to (the default), If needed, or Never. The solver never places you
    at a place marked Never.

Only the free times are needed. If you leave the rest alone, you count as happy with every place and
role.

Free time uses clock ranges rather than talk links. If a talk moves to a different hour, your time
range keeps its original meaning. An evening range can cross midnight up to `06:00` the next day.

If you remove free time that covers an assigned duty, the app keeps the assignment and flags it for
organizers. If you restore that free time, the flag clears.

### See your duties

The Staffing link in the header, and the Staffing tab in the mobile bottom bar, open My duties
(`/staffing/mine/`). For organizers they open the staffing grid. My duties shows:

- A request to enter your free times, as long as you gave none.
- Open now: open spots that start soon and match your eligibility.
- Swap offers from other volunteers that you could take.
- Your upcoming duties. If you have two roles in one talk, it is listed once with both. Each duty
    has a button to give it up or to offer a swap, for all of your roles in it or only some.
- Your numbered ask list for each day, with up and down arrows to change priority.
- Talks that you marked to attend in the audience.
- A private calendar link for your duties.

### Use the staffing grid

Open Who is where (`/staffing/`) to see every talk and shift of a day with the people in it. The old
path `/talks/chairs/` redirects here. On phones, the page shows a single-column agenda by default,
with a toggle for the full room-and-station grid.

Today's grid leaves out what is over. Select Show what is over to see it. Any other day you pick is
shown whole.

On each talk or shift card, you can take two actions:

1. Select Ask for this on an open role to request that spot. The app adds the ask to the end of your
    daily list.
2. Select I want to watch this on a talk to keep that time free. The solver then never plans you
    elsewhere during it. Select Undo to take it back.

Earlier versions had a For me menu on each card to rate a single talk or shift. Ratings given there
still count. You can see and remove them under Preferences on the availability page.

Your daily ask order matters only when two asks overlap in time. Each ask shows which other asks it
overlaps. If an ask has no overlap, the solver treats it as a first choice.

An ask for a specific duty is valid even outside your declared free time. The page shows a warning
so you notice any accidental click. An ask or audience plan that overlaps an existing assignment is
refused.

### Give up, swap, or take open spots

If you cannot attend an assigned duty, you have two ways to hand it off:

- Offer a swap from `/staffing/assignments/<id>/swap/`. You can offer the spot to all volunteers at
    the event or to one colleague. When an eligible volunteer accepts the `SwapOffer`, the app
    transfers the assignment atomically.
- Give up the spot right away with the give-up button and an optional reason. The slot opens at once
    for other volunteers, and organizers see who gave it up and why. The system marks the duty so
    later solver runs do not assign it back to you unless you ask for it again.

Shortly before a duty starts, waiting for an organizer is too slow. Within the event take window (30
minutes before start by default, configured in `StaffingSettings`), open slots offer a Take it
button. Tap Take it to claim the spot immediately under the standard overlap and combinable-role
rules.

### Update room capacity and sync your calendar

When you help at a room door, open the talk page to tap Open, Filling up, or Full under Room
capacity. The request posts to `/staffing/rooms/<room-id>/capacity/` and shows a live badge on the
schedule, talk list, talk detail, and kiosk displays. Stale flags revert to Open after 90 minutes.

To sync your duties into a phone calendar app, create a signed feed link on My duties. The feed
serves your assigned duties at `/staffing/calendar/<signed-token>.ics`. If a link leaks, reset or
revoke it on the same page to invalidate older URLs at once.

## Organizer guide

This section covers setting up roles and stations, managing manual assignments, running on-site
check-in, and scheduling reminder emails.

### Set up roles, stations, and shifts

Open the event in Django Admin to configure staffing for that event. Every new event starts with one
talk role named Session Chair.

1. Add or edit `StaffRole` entries in the event inline. Set name, description, scope (talks or
    shifts), default slots per talk, importance (nice to have, normal, or essential), combinable
    flag, display order, and active flag.
2. Add `Station` entries for non-talk areas such as Reception or Badge Control.
3. Open a station in Django Admin and run Generate a day of shifts to create back-to-back shifts for
    a day, start time, end time, shift length, and role counts.
4. If one talk needs a custom headcount for a role, set `TalkRoleSlots` on that talk in Django
    Admin. Set slots to `0` to remove a role from that talk.

Turn off Combinable for roles that require full attention, such as A/V operator. If you lower a slot
count below the current assignment count, the app keeps existing volunteers and marks extra slots
with an extra badge for manual review.

### Assign volunteers manually

Superusers see every volunteer ask, with its place in that person's order, on each card in
`/staffing/`.

1. Select Assign or Change on any slot to open the volunteer picker. The picker groups volunteers by
    fit: asked for this duty, free with favorite place and role, free, declared nothing,
    unavailable or unwilling, and busy elsewhere.
2. Review each volunteer's daily duty load and warning note. Select a volunteer to assign the slot,
    or select Clear this spot to empty it.
3. Select Lock on an automatic assignment if you want future solver runs to keep it unchanged.

The grid blocks assignments that put one person in two places at once or violate a non-combinable
role. Tight place-change gaps, audience conflicts, and preference overrides display a warning while
still letting the organizer save.

### Run on-site check-in and reminders

Open `/staffing/check-in/` during the conference to monitor live staffing. The board shows every
duty running now or starting within the next 30, 60, or 120 minutes, with counts for total spots,
checked in, waiting, and unfilled.

1. Tap Check in next to a volunteer when they arrive at the room or station.
2. Leave the tab open to auto-refresh every 30 seconds while the tab is visible.

To send automatic pre-duty reminder emails, run
[`send_staffing_reminders`](../reference/management-commands.md#send_staffing_reminders) from a host
cron job every 5 minutes. Each assignment stores `reminder_sent_at` when claimed, so volunteers
receive at most one reminder per duty.

### Emails about new and changed duties

Volunteers do not have to reload the page to learn what they are doing. The app remembers what each
volunteer was last told (`DutyNotice`), compares it with their duties now, and emails what is new,
what changed, and what is no longer theirs, followed by their full list.

- **When you apply a plan**, everyone whose duties changed gets the email right away.
- **After any other change** (an assignment by hand, an edit in the admin, a talk moved by the
    Pretalx import), the cron job `send_staffing_reminders` sends it once that volunteer's duties
    stayed the same for 10 minutes. A change to something that starts within the hour does not wait.
- **A volunteer's own changes** are not emailed to them. When someone accepts a swap, the volunteer
    who offered it is told.

Only the time, the place, and the roles count as a change. A corrected title does not. Hidden talks
and talks without a time are left out.

To turn these emails off for one event, clear Notify changes in its staffing settings. Set
[`SITE_URL`](../getting-started/configuration.md) so that emails sent by the cron job can link to
the site.

!!! note "The first run after an upgrade"

    Nobody was told anything yet, so each volunteer with upcoming duties gets one email that lists them.

### The automatic allocation

Open `/staffing/allocation/` as a manager or a superuser to review coverage counts, volunteer
declarations, and items under Needs your attention (open given-up spots, flagged availability
conflicts, and duties held by deactivated users).

1. Choose a mode: Plan again (`full`) replaces unlocked automatic assignments outside the take
    window, while Only fill empty slots (`fill_gaps`) keeps every existing assignment.
2. Optionally restrict the run to one day or one room. Other days and rooms stay fixed.
3. Choose search effort: quick, normal, or thorough.
4. Start the run. Django 6 `django.tasks` computes the plan in a background thread and updates the
    page when the preview is ready.
5. Inspect the preview: added and removed assignments, reasons for unfilled spots, asks not granted,
    and per-volunteer hours.
6. Select Apply this plan to commit the assignments and email everyone whose duties changed, or
    Discard to drop the preview.

Nothing changes in the live schedule until you apply the preview. If the schedule, assignments, or
volunteer availability change after computation, the input fingerprint no longer matches and the app
refuses to apply the stale preview. Start a new run instead.

A run never changes:

- Manual assignments made by a manager or a superuser.
- Assignments flagged for an availability change.
- Spots that volunteers took inside the take window.
- Locked automatic assignments.
- Duties that already ended, are running now, or start inside the take window.
- Hidden talks.

## Solver reference

This section describes the CP-SAT (constraint programming optimization) solver in
`staffing/solver.py` and its scoring model.

### Hard rules

The solver never breaks a hard rule. If no valid assignment exists, the slot stays open.

- A volunteer fills a duty only if they marked the whole slot free or asked for that duty.
- A volunteer never works at a place marked Never.
- A volunteer holds at most one duty at any moment across talks and shifts.
- A volunteer never works during a talk they reserved to attend in the audience.
- A role receives at most its configured slot count.
- A volunteer never takes a role marked Never unless they asked for it on that specific duty.
- Non-combinable roles are never paired with another role in the same duty.
- A volunteer stays within their declared daily hour limit.
- By default, a volunteer does not receive back-to-back duties in different places within the
    configured transition time. Organizers can relax this per event in `StaffingSettings` at a score
    penalty.

### Scoring weights

Among all valid plans, the solver maximizes the total score:

| Goal                                           | Points                             |
| ---------------------------------------------- | ---------------------------------- |
| Fill an open slot                              | 1000 multiplied by role importance |
| Grant an ask by daily rank                     | 400 minus 50 per rank, minimum 200 |
| Keep an earlier automatic assignment           | 80                                 |
| Duty preference: Favorite, Happy to, If needed | 60, 30, 10                         |
| Role preference: Favorite, Happy to, If needed | 30, 15, 5                          |
| Stay in the same room or station after a duty  | 25                                 |
| Hold a second combinable role in the same duty | -300                               |

The solver also penalizes minutes above the even share per volunteer and the highest individual load
across days. This penalty decides who fills a slot, never whether it is filled: the points for a
filled slot are raised by the most that the longest open duty can cost in fairness. Ties break by
earlier `VolunteerProfile.submitted_at` timestamp.

Days solve sequentially in chronological order, carrying cumulative minutes forward to keep
cross-day load fair while keeping each daily model fast. Search order is deterministic for a fixed
`STAFFING_SOLVER_WORKERS` value.

### Running it from the shell

Run [`allocate_staff`](../reference/management-commands.md#allocate_staff) from the command line to
compute or apply the same plans:

```bash
uv run python manage.py allocate_staff --event pyconde-pydata-2026 --date 2026-04-15
```

### Limits

- `Talk.session_chair` remains in the database as a legacy column and is unused.
- Web-triggered runs execute in a background thread of the web process. If the process restarts
    during a run, the page marks the run stalled after 10 minutes so you can start a new run.
- Only one allocation run can execute at a time, also when it is for another event. Each one keeps
    several processor cores of the web server busy.
- Free time applies across all places. A volunteer cannot limit a time block to certain rooms. Never
    on a room or station rules it out at all times.
