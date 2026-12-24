---
icon: lucide/shield
---

# Authentication

The portal supports two sign-in methods built on [django-allauth] and a custom user model:

- Passwordless email codes for everyone, administrators included.
- Optional Discord OAuth (Open Authorization) login with server role mapping.

The Django Admin site has no login of its own. It sends visitors to the portal's login.

The custom user model in
[`users/models.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/models.py) uses
the email address as the login identifier. `CustomUser.save()` enforces that regular accounts carry
an unusable password and only superusers hold a real password, for
[emergencies](#when-no-email-gets-out).

## Passwordless email login

Regular attendees never create a password. They enter an email address, select an event, receive a
one-time code by email, and submit that code to sign in (`ACCOUNT_LOGIN_BY_CODE_ENABLED = True`).

### Login flow

```mermaid
sequenceDiagram
    actor User
    participant App as Talks app
    participant API as Validation API
    participant Mail as Email (Mailpit in dev)

    User->>App: Enter email, pick event
    App->>App: is_email_authorized()?
    alt Whitelisted or superuser
        App-->>App: Allowed
    else Already linked to event
        App-->>App: Allowed
    else Needs validation
        App->>API: Validate email for event
        API-->>App: valid / not valid
    end
    App->>App: Keep event access in session
    App->>Mail: Send one-time login code
    User->>Mail: Read the code
    User->>App: Submit code
    App->>App: Create user if new, verify email, link to event
    App-->>User: Logged in
```

### Authorization before a code is sent

[`CustomRequestLoginCodeView`](https://github.com/PioneersHub/conference-portal/blob/main/users/views.py)
and
[`AccountAdapter.is_email_authorized`](https://github.com/PioneersHub/conference-portal/blob/main/users/adapters.py)
decide whether an email address can request a code in this order:

1. Whitelist or superuser: addresses in `AUTHORIZED_EMAILS_WHITELIST` (case-insensitive, whitespace
    trimmed) and active superusers always pass.
2. Existing event membership: active users already linked to the selected event pass right away. An
    event can [check their tickets again](#checking-tickets-again) once they have signed in.
3. Public event: if the selected event visibility is `PUBLIC`, any valid email passes without
    calling an API.
4. Validation API: the app calls the event's `validation_api_url` (or
    `EMAIL_VALIDATION_API_URL_FALLBACK`). If valid, the app emails the code.

Deactivated accounts (`is_active = False`) fail before any API call or event check. If no validation
API is configured on a non-public event, non-privileged emails are refused.

Submitting the email form creates no account and grants no event access. An address without an
account gets a code too, and the app creates the account when that code comes back
([`users/login_code.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/login_code.py)).
So a bot that types in addresses leaves nothing in the database. The app stores the pending event
link, ticket id, display name, and staff flags in the user session. When the user submits the
emailed code, the app verifies the email address and applies those pending details. Pending data
expires with the login code after `ACCOUNT_LOGIN_BY_CODE_TIMEOUT`.

### Bot check on the sign-in form

If both `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY` are set, the form has to pass a Cloudflare
Turnstile check first. A failed check stops the request before anything else happens: no mail, no
validation API call, and no attempt counted against the address. Most people see no puzzle. The
check needs JavaScript; a person without it can sign in with Discord. See
[Cloudflare Turnstile](configuration.md#cloudflare-turnstile).

### Ticket details from the validation API

Each validation request sends `"include": ["name", "ticket_id", "is_organizer", "is_volunteer"]`.
`valid` has to be a JSON `true` or `false`. The app reads anything else, such as `1` or `"true"`, as
no ticket and logs a warning. When the API answers `"valid": true`, the app applies the returned
fields once the login code is entered:

- Name fills `display_name` only if `display_name` is blank and passes length and character rules.
    The app never overwrites a name that the user set on their profile.
- Ticket id creates a `Ticket` record for the event. If another account already holds that ticket
    id, the app logs a warning and leaves the existing record untouched.
- If `is_organizer` or `is_volunteer` is `true`, the user becomes a volunteer of the event. With
    `is_organizer` the user also moderates its Q&A. The app trusts these flags only from the event's
    own `validation_api_url`, never from `EMAIL_VALIDATION_API_URL_FALLBACK`.

A later ticket check never takes these rights away, because administrators also give them by hand.
Older APIs that ignore `include` return `valid` alone and copy no extra fields.

### Checking tickets again

One successful ticket check is enough. People who have access to an event keep it, also when the
ticket is cancelled or passed on later. This keeps the load on the ticket API low.

To check again, switch on "Check tickets again" (`Event.recheck_tickets`) on the event's admin page.
Each time a ticket holder signs in, with an email code or with Discord, the app then asks the ticket
API about all their verified addresses. If the API answers `"valid": false` (or 404) for every one
of them, the app removes the access and the stored ticket, and tells the person. This also counts
when they picked another event on the form. Their other open sessions lose the access at the same
moment. The next time they ask for a code for this event, they get none.

- No clear answer, such as a timeout or a server error, changes nothing.
- Only access that came from a ticket can end this way. Superusers, accounts with a whitelisted
    address, people with a right at the event, and access given by an administrator, a Discord role
    or a merged account are not checked.
- The check runs after the sign-in, so typing somebody's address on the form does not start it. A
    person who stays signed in is not checked.
- After an API answered "no" by mistake, people get their access back with the next sign-in for the
    event.
- A Discord role that may sign in still opens the `DEFAULT_EVENT`, with or without a ticket.

### Code lifetime and rate limits

| Behavior           | Configuration and value                                                                    |
| ------------------ | ------------------------------------------------------------------------------------------ |
| Code validity      | `ACCOUNT_LOGIN_BY_CODE_TIMEOUT` (default 300 seconds)                                      |
| Code attempts      | `ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS` (3 attempts)                                          |
| Code requests      | 5 per 5 minutes per email, plus `LOGIN_CODE_IP_RATE_LIMIT` per IP (default 1000 per 5 min) |
| Email confirmation | 3 per 3 minutes per account                                                                |

Most rate limits count per account because venue attendees share one public IP address. Code
requests add a loose per-IP cap so one host cannot flood arbitrary addresses. Set
`ALLAUTH_TRUSTED_PROXY_COUNT` accurately behind Nginx so rate limits and `auth.log` read the real
client IP.

### One answer for every address

The sign-in form shows the code page for every address, also for one that may not sign in. So nobody
can use it to find out who holds a ticket or who is an administrator. A refused address gets no
mail, and no code works for it. The code page tells people what to check when no mail comes: the
spam folder, the event, and the address of the ticket.

When somebody reports that no code arrives, look for `Unauthorized access attempt` in the log. It
means that the ticket check said no.

Two differences remain. A request that sends a mail takes a little longer, and while the mail server
is down only an accepted address gets an error message. The page where a signed-in Discord user adds
a ticket address still says when an address has no ticket. Only people with an allowed Discord role
reach it, and `ADD_EMAIL_RATE_LIMIT` limits how often they can ask.

## Discord OAuth

Attendees and volunteers on the conference Discord server can sign in with Discord when `DISCORD_*`
environment variables are configured. The custom adapter lives in
[`users/adapters_social.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/adapters_social.py).

### Guild membership and role mapping

During Discord login, the adapter fetches the member's guild roles via
`GET /users/@me/guilds/{guild_id}/member` (scope `guilds.members.read`) and maps role IDs through
`DISCORD_ROLES`:

| Variable                | Effect                                                                     |
| ----------------------- | -------------------------------------------------------------------------- |
| `DISCORD_GUILD_ID`      | Required Discord server ID. Non-members are rejected.                      |
| `DISCORD_ROLES`         | JSON map from role name to Discord role ID.                                |
| `DISCORD_ALLOWED_ROLES` | Member must hold at least one listed role to sign in. Empty allows no one. |
| `DISCORD_ADMIN_ROLES`   | Holding a listed role grants `is_superuser` and `is_staff`.                |

Admin roles work in both directions, but not at the same moments:

- The adapter switches the two flags on when someone connects Discord, by signup, connect, or merge.
- It takes them back at the first Discord login without an admin role, and when the Discord account
    is removed. Flags set by hand stay, and so do flags given before December 2026, because their
    origin was not recorded.
- Flags that were taken back do not return with the role. Set them by hand, or let the person remove
    and connect Discord again.

Someone who never signs in with Discord again keeps the flags, so look through the list of
superusers once a year. Keep at least one superuser whose flags were set by hand: an empty
`DISCORD_ADMIN_ROLES` takes the flags from everyone who got them through Discord.

### Rights from Discord roles

What a role may do is set per event, because teams differ from one conference to the next:

1. Open the event in Django Admin.
2. In Rights of Discord roles, add a row for each role and tick what it may do: volunteer, moderate
    the Q&A, edit talks, or manage the volunteers.
3. Save the event.

For example, `session_chair` and `moderator` moderate the Q&A, `volunteer` only volunteers, and
`video` and `program` edit talks. The list offers the roles that are in both `DISCORD_ROLES` and
`DISCORD_ALLOWED_ROLES`.

The rights apply each time someone signs in with Discord, at active events only:

- A new role, or a new tick in the table, gives the right and access to the event.
- A lost role, or a removed tick, takes the right away again. Access to the event stays.
- A right given by hand or by a ticket is never taken away.
- A right that an administrator removed from a user does not come back while the role stays the
    same.
- Removing the Discord account from the profile takes away the rights that came from Discord.

The app hears about a changed role only when the person signs in with Discord. Someone who is signed
in, or who signs in with an email code, keeps the old rights until then. To act at once, for example
when someone leaves the team, remove the right in the user's record.

### Link and merge accounts

- Existing email match: if the verified Discord email matches an existing `EmailAddress`, the
    adapter connects Discord to that account instead of creating a duplicate.
- Duplicate merge: if a signed-in user connects a Discord account already tied to an orphan
    Discord-only account, `users/merge.py` moves the orphan's owned records (saved talks, ratings,
    notes, Q&A, staffing records, Open Space proposals and interests, tickets, and verified emails)
    onto the signed-in account and deletes the orphan.
- Default event: new Discord logins and newly connected Discord accounts link to `DEFAULT_EVENT`
    when configured.
- Inactive or unverified accounts: deactivated accounts stop with `inactive`. Unverified Discord
    emails stop with `email_unverified`.

Failed Discord logins redirect to the login page with an error code:

| Error              | Cause                                                     |
| ------------------ | --------------------------------------------------------- |
| `missing_role`     | Member holds none of the roles in `DISCORD_ALLOWED_ROLES` |
| `not_in_server`    | User is not a member of `DISCORD_GUILD_ID`                |
| `discord_error`    | Discord API failed or returned an invalid payload         |
| `email_unverified` | Discord email is not verified                             |
| `inactive`         | Matched portal account is deactivated                     |

### Disconnect Discord safely

Because regular accounts have no password, `PasswordlessDisconnectForm` in
[`users/forms.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/forms.py) blocks
removing the last Discord login unless the account holds a verified email recognized by the ticket
validation API. Discord-only users can add and verify a ticket email first on the connected-accounts
page
([`users/views_connections.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/views_connections.py)).

### Notices about sign-in methods

When someone connects or removes a Discord account, or adds an email address, the app mails the
owner of the account. A new address is announced to every address the account had before, because
only the new one received a code. The earlier addresses still work for signing in. To take one away,
delete it under Email addresses in Django Admin.

## Admin login

Administrators open `/<DJANGO_ADMIN_URL>` (default `/admin/`) and sign in on the portal's login,
with an emailed code or with Discord. Active superusers need no ticket and no event access for that,
but their address has to receive email.

The portal sends at most 5 codes in 5 minutes to one address, and requests by strangers count too.
So someone who knows the address of an administrator can keep them from getting a code. Connect a
Discord account to have a second way in, or use the switch below.

### When no email gets out

Superusers have a password too, which counts only while the emergency switch is on:

1. On the server, set `ADMIN_PASSWORD_LOGIN=true` in the `.env` file.
2. Restart the web container: `docker compose up -d`.
3. Open `/<DJANGO_ADMIN_URL>login/` and sign in with email address and password.
4. Set the variable back to `false`, and restart again.

Nothing limits how often someone may guess a password on that form, so do not leave the switch on.
Passwords hash with Argon2 (`PASSWORD_HASHERS`), and `AUTH_PASSWORD_VALIDATORS` refuses weak ones.

### Account types

The Django Admin user creation form offers three account types:

- Regular user: attendee with no password and no admin access.
- Team member: volunteer, Q&A moderator, talk editor, or manager of the volunteers of some events,
    with no password.
- Superuser: organizer with an emergency password, `is_superuser`, and `is_staff`.

### Rights at one event

Each right counts for single events. At every other event the person is a regular attendee.

| Right                 | Field              | What it allows                                                                                    |
| --------------------- | ------------------ | ------------------------------------------------------------------------------------------------- |
| Volunteer             | `staff_events`     | Take duties on `/staffing/`, and update room capacity.                                            |
| Moderate the Q&A      | `moderated_events` | Approve, reject, and answer questions, and see rating summaries.                                  |
| Edit talks            | `edited_events`    | Change the event's talks in the admin, for example the video link.                                |
| Manage the volunteers | `managed_events`   | Assign volunteers, run the allocation, use the check-in board. Includes the right to take duties. |

A user can have any mix of them. They come from a [Discord role](#rights-from-discord-roles), from
the ticket, or from an administrator:

1. Open the user record in Django Admin.
2. In the Events section, add the event to each right the user needs.
3. Save the user.

The admin adds the event to `user.events` as well, so the user can open the event.

Talk editors see an Edit talk button on the talk page. It opens the admin site, where they find the
talks of their events and nothing else. They cannot add or delete talks, move a talk to another
event, change its Pretalx link, see ratings, or open the change history.

Django's own staff status (`is_staff`) gives none of these rights. It opens the admin site for
people who also have Django permissions, for example through a group. Without a permission it shows
an empty page, so most people do not need it.

Only superusers can hand out admin rights, change or delete a superuser, or create one. Even so, the
Django permission "Can change user" is a powerful one: whoever has it can change the email address
of any other account, and so receive its sign-in codes. Give it only to people you would trust with
that.

## Display names and log privacy

Each user can set an optional `display_name` for public Q&A attribution. Validators in
[`users/validators.py`](https://github.com/PioneersHub/conference-portal/blob/main/users/validators.py)
require at least two visible characters, reject invisible Unicode characters, and require at least
one letter or digit. If blank, the UI falls back to full name, then masked email, then Anonymous.

To protect personal email addresses:

- Log hashing: with `LOG_EMAIL_HASH=True` (the default), auth logs record a keyed SHA-256 HMAC
    (Hash-based Message Authentication Code) via `hash_email()` in
    [`utils/email_utils.py`](https://github.com/PioneersHub/conference-portal/blob/main/utils/email_utils.py)
    instead of clear-text email addresses. An address inside an error message or a traceback
    becomes `<email>`.
- Public masking: `obfuscate_email()` masks addresses shown in public UI fallbacks (for example
    `j***e@e***e.com`).
- Error tracking: `SENTRY_SEND_DEFAULT_PII` defaults to `False`, so Sentry receives no user
    identifiers, cookies, or request bodies unless explicitly enabled.

## Test users in development

`scripts/dev-setup.sh` creates four local accounts (see [Getting started](index.md)):

| Email               | Login method | Notes                                       |
| ------------------- | ------------ | ------------------------------------------- |
| `user1@example.com` | Email code   | Regular attendee. Read the code in Mailpit. |
| `user2@example.com` | Email code   | Regular attendee.                           |
| `mod@example.com`   | Email code   | Volunteer and moderator of one event.       |
| `admin@example.com` | Email code   | Superuser for `/admin/`.                    |

In local development, Mailpit captures every outgoing email at <http://localhost:8025>. The
superuser's emergency password is `admin`. Never use the local `admin`/`admin` credentials or the
development secret key in production.

[django-allauth]: https://docs.allauth.org/
