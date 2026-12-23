---
icon: lucide/palette
---

# Frontend

The frontend is server-rendered Django templates styled with Tailwind CSS and made interactive with
HTMX. There is no JavaScript build step and no SPA framework: pages are HTML, and small fragments
are swapped in over the wire. The hand-written JavaScript is limited to a few small scripts:
`static/js/site.js` for page behavior (the dark-mode toggle, the filter-panel opener, forms that
submit on change, the rating widget, and the Q&A form), the bookmark store for logged-out visitors
(`static/js/saved-talks.js`), and the video player hooks on the talk page.

!!! warning "No inline event handlers, and inline scripts need the nonce"

    The Content-Security-Policy (`SECURE_CSP` in `event_talks/settings.py`) runs an inline script only
    when it carries the response's nonce, and never runs an `onclick=`-style attribute or `eval()`.
    Write `<script nonce="{{ csp_nonce }}">` for a script in a full page. For anything else, add a
    `data-` attribute and handle it in `static/js/site.js` by event delegation. A script inside an HTMX
    fragment cannot work at all, because the fragment's nonce is not the page's, so htmx is configured
    not to run them. `event_talks/tests/test_csp.py` scans the templates for both mistakes.

## Tailwind CSS v4

Styling uses [Tailwind CSS v4](https://tailwindcss.com/) through the standalone binary, so there is
no Node toolchain to install. The dev setup script downloads the binary (or symlinks one already on
`PATH`) into the virtualenv
([`scripts/dev-setup.sh`](https://github.com/PioneersHub/conference-portal/blob/main/scripts/dev-setup.sh)),
then compiles the stylesheet:

```bash
# Watch and rebuild on change (DEBUG mode)
tailwindcss -i ./assets/css/input.css -o ./static/css/tailwind.min.css --watch

# One-off minified build (production / collectstatic)
tailwindcss -i ./assets/css/input.css -o ./static/css/tailwind.min.css --minify
```

The source stylesheet is
[`assets/css/input.css`](https://github.com/PioneersHub/conference-portal/blob/main/assets/css/input.css).
It uses Tailwind v4's CSS-first configuration:

- `@source` directives tell Tailwind to scan `templates/**.html` and `static/js/**.js` for the
    classes actually used.
- `@theme` defines the brand palette (the PyCon DE / PyData blues, greens, yellow, red, pink),
    typography, spacing, breakpoints, and easing as CSS custom properties.
- `@layer components` defines reusable classes such as `.btn-primary`, `.card`, `.badge-*`,
    `.alert-*`, the `.app-body` / `.app-nav` / `.app-main` / `.app-footer` layout shell, and the
    phone chrome (`.bottom-nav`, `.segmented`, `.day-pill`, `.filter-panel`, `.agenda-card`), each
    with light and dark variants.
- `@layer utilities` adds neutral text and border tones (`.text-muted`, `.border-weak`, ...) and the
    talk-state helpers (`.card-bg-current`, `.ring-upcoming`, the schedule-grid overrides).

The compiled output is served as a regular static file, linked from `base.html`.

## HTMX

[HTMX](https://four.htmx.org/) 4 drives every dynamic interaction. The script comes from
[django-htmx](https://django-htmx.readthedocs.io/), which ships it as a static file, so a package
upgrade also upgrades htmx. `base.html` loads `django_htmx/htmx-4.min.js` with a plain script tag,
not with the `htmx_script` template tag. Under `DEBUG` that tag adds a helper script that stops the
swap of every 4xx and 5xx response, and that would hide the error fragments below in development
only.

On the server, django-htmx's middleware attaches the HTMX request headers to the request as
`request.htmx`. The helpers in
[`talks/utils.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/utils.py) read
that object:

- `wants_htmx_fragment()` decides between a full page and a fragment. It is true for an HTMX
    request, except when htmx 4 sends `HX-Request-Type: full`. htmx does that to restore a history
    entry into the body and for a control with `hx-select`, and both need the whole page.
- `htmx_target_id()` returns the id of the swap target. htmx 4 sends the target as `tag#id`.
- `htmx_details()` returns `request.htmx` with the right type for anything else.

Responses set HTMX headers with the `django_htmx.http` helpers, for example `retarget()` and
`reswap()`, not by hand.

Because one URL can return two different bodies, `event_talks.middleware.VaryOnHtmxMiddleware` adds
`Vary: HX-Request, HX-Request-Type` to every response. Without it, the browser can cache a fragment
under the page URL and show the fragment alone on a back navigation.

htmx 4 swaps the body of every response, a 4xx or 5xx one too. A listener in `static/js/site.js`
cancels the swap of an error response, unless the view marked the body as a fragment for the page
with the `HX-Error-Fragment` header. Without the listener, a 404 page or the CSRF failure page would
land inside a small part of the page.

Attributes are not inherited in htmx 4. Put each `hx-*` attribute on the element that makes the
request, or add the `:inherited` suffix on the ancestor when inheritance is the intent. Events use
the htmx 4 names, for example `htmx:after:swap` and `htmx:after:process`.

### Common patterns

- **Live dashboard updates.** The home page (`home.html`) has two containers that poll on a timer:
    `hx-get` the `dashboard_stats` and `upcoming_talks` partials with
    `hx-trigger="load, every 300s"` and `hx-swap="innerHTML"`. They render once on load and refresh
    every five minutes without a full reload. The `upcoming_talks` view is additionally
    `cache_page`-d for 30 seconds and varies on the session cookie.
- **Search and filtering.** The talk list (`talks/talk_list.html`) wires the search box and the
    filter selects to `hx-get` the same `talk_list` URL into `#talks-container`, with `hx-trigger`
    debouncing keystrokes (`keyup changed delay:300ms`) and reacting to select changes.
    `hx-push-url="true"` keeps the URL shareable, `hx-include` submits both forms together, and an
    `hx-indicator` spinner shows during the request. The list container itself also polls
    (`every 300s`) so a long-open list stays current. It answers 204 while its fingerprint still
    matches, and a hidden tab skips it. Matched terms are wrapped with the `highlight` filter. The
    event-dependent selects come from `partials/filter_selects.html`, rendered once in the form and
    once with `hx-swap-oob` so switching event cannot leave another event's room or track selected.
- **Ratings.** The rating widget posts a score (and optional comment) and the view returns the
    re-rendered widget. It also uses out-of-band swaps to update the star summary shown next to the
    talk title elsewhere on the page, so a single response updates two places at once.
- **Q&A voting.** The vote button (`questions/vote_button.html`) issues `hx-post` to
    `question_vote`, passing the current `status_filter` via `hx-vals`, then swaps the whole
    `#question-list` (`hx-swap="outerHTML"`) so the re-sorted, re-counted list comes back in one
    round trip.
- **Saving talks.** The bookmark posts to `toggle_save_talk` and "Attend" to `toggle_going`. Each
    tap can change both buttons, so they share one container, which the answer redraws:
    `#save-btn-{pk}` (`partials/save_button.html`) or, on schedule and home page cards,
    `#sched-save-{variant}{pk}` (`partials/schedule_save_button.html`). They also share an `hx-sync`
    queue, which ignores a tap while the last one is still on its way. The answer also brings the
    clash banner out-of-band, and `static/js/site.js` then shows or hides the "Conflict" badges of
    all cards to match the banner.

!!! note "CSRF with HTMX"

    `static/js/site.js` listens for `htmx:config:request` and attaches `X-CSRFToken` from the hidden
    `#csrf-form` token in `base.html` to every non-GET HTMX request automatically, so individual
    `hx-post` controls do not repeat `hx-headers`.

## Responsive layout

Most attendees read this site on a phone during the conference, so the templates are written phone
first and grow into the desktop layout, with `md` (768px) as the line between "phone" and
"everything else".

**Two navigation bars, one markup.** Below `md` the primary navigation is a fixed bottom tab bar
([`partials/bottom_nav.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/partials/bottom_nav.html));
from `md` up it is the header links. Both are always rendered and `.bottom-nav`/`md:hidden` decide
which one shows, so there is no user-agent sniffing and no JavaScript involved. The tab list itself
comes from `nav_tags.py`, since it depends on the visitor: Talks, Schedule, and Saved are dropped
for a logged-out visitor with no public event; when a public event exists, Saved is shown for
anonymous visitors too and filters their `localStorage` bookmarks client-side on the talk list.
Volunteers get a Staffing tab in place of Home so the bar stays within five tabs. The current tab is
resolved from `request.resolver_match.url_name` and marked with `aria-current="page"`, which is also
what the stylesheet keys the selected look on.

**Two shapes for wide data.** Where a layout cannot survive a 360px screen, the template renders
both shapes and CSS picks one:

- The schedule is a room-per-column grid from `md` up and a single column of time slots below it
    (`.agenda-slot`, `.agenda-card`), so a phone never scrolls sideways. Every talk is therefore in
    the markup twice, which is why `schedule_save_button.html` takes a `variant` for its wrapper id:
    two elements with the same id would send both buttons' HTMX swaps to whichever came first.
    `?view=grid` overrides the breakpoint for visitors who would rather scroll the grid sideways on
    their phone: it sets `data-view="grid"` on the `.schedule-layout` wrapper, and the attribute
    selector outranks the media query at every width. Only `grid` is honoured, since the agenda is
    what the viewport already picks; the parameter has no effect from `md` up, which is why the
    Agenda/Grid switch is hidden there. The day pills, the filter form and Clear all all carry the
    parameter, so a phone visitor is not dropped back to the agenda on the next tap.
- The multi-event stats panel is a table from `sm` up and one block per event below it.

**Filters collapse.** The talk list and the schedule put their filters in a `<details data-filters>`
disclosure that is marked up closed, and `static/js/site.js` opens it from `md` up. Closed by
default rather than open-and-closed-by-script, so a phone does not paint the long version and
reflow. The summary carries a marker when a filter is applied, so a closed panel cannot filter the
list silently.

**Touch and viewport.** Interactive elements are at least 44px tall on a phone, form controls are
16px up to `sm` (anything smaller makes iOS Safari zoom the page when a field takes focus), the
viewport meta sets `viewport-fit=cover` so `env(safe-area-inset-bottom)` reports a real value, and
`.app-body` reserves the tab bar's height below `md` and uses `100dvh` where supported.

## Template layout

Templates live under
[`templates/`](https://github.com/PioneersHub/conference-portal/tree/main/templates), loaded with
Django's cached loader. The structure:

- `base.html` - the shell every page extends: the `<head>`, the top navigation, the content block,
    the footer (built from the `brand_*` context variables), and the script that sets the theme
    before first paint (the one inline script there, with the CSP nonce).
- `home.html`, `404.html`, `500.html` - top-level pages.
- `partials/` - cross-app fragments (`bottom_nav.html`, `event_selector.html`, `alert_error.html`,
    `useful_link_card.html`, `language_selector.html`).
- Per-app directories: `talks/` (with `talks/partials/` and `talks/questions/` for HTMX fragments),
    `users/`, `account/`, `socialaccount/`, and `admin/` overrides.

The HTMX fragments (the `*_fragment.html`, `*_widget.html`, and button partials) are deliberately
small and self-contained so a view can render exactly one of them in response to an interaction.

## SVG icons

Icons are inlined from `.svg` files rather than referenced with `<img src>`, which lets them inherit
color and size from Tailwind classes. The files live in the
[`assets/svg/`](https://github.com/PioneersHub/conference-portal/tree/main/assets/svg) directory,
and the `svg` template tag in
[`talks/templatetags/svg_tags.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/templatetags/svg_tags.py)
reads and injects them:

```django
{% load svg_tags %}
{% svg 'calendar' "h-4 w-4 mr-1" %}
```

The tag reads `assets/svg/<name>.svg`, optionally injects the given CSS classes onto the `<svg>`
element, and marks the result safe. Reads are cached with `lru_cache`, and the resolved path is
checked to stay inside the `assets/svg/` directory to guard against path traversal. The event logo
is rendered the same way when `logo_svg_name` is used without an uploaded `Event.logo`.

When an organizer uploads `Event.icon` in Django Admin, Pillow generates all favicon and PWA icon
derivatives in media storage (`brand_media_icons`). `/site.webmanifest` is rendered dynamically per
event by `events.views.site_webmanifest`. If an event has no uploaded icon, `base.html` falls back
to static files under `static/images/<event slug>/` (`BRAND_ASSET_FILES` in
`event_talks/context_processors.py`: `favicon.ico`, `apple-touch-icon.png`, `favicon-32x32.png`, and
`favicon-16x16.png`), and finally to `static/images/favicon.ico`. Without this fallback, a new event
added in the admin would answer 500 on every page in production, where a static file that is not in
the manifest raises.

## Dark mode

Dark mode is class-based: the `dark` class on `<html>` flips every `dark:` Tailwind variant. The
logic is split in two places:

- A small inline script in the `<head>` of
    [`base.html`](https://github.com/PioneersHub/conference-portal/blob/main/templates/base.html)
    (with the CSP nonce) runs before first paint, reading the saved preference from `localStorage`
    (or the OS `prefers-color-scheme`) and adding the `dark` class immediately. This prevents a
    flash of the wrong theme.
- The toggle button, handled in `static/js/site.js`, swaps a sun/moon icon, toggles the class,
    persists the choice to `localStorage`, and adds a short transition class for a smooth fade.
- When no explicit preference is stored, the page follows live OS theme changes.

The stylesheet declares the variant with `@variant dark (&:where(.dark, .dark *))` and includes dark
overrides for elements that use inline Tailwind classes (the schedule grid, prose blocks, and form
inputs).

## Template tags

The custom tags and filters live in
[`talks/templatetags/`](https://github.com/PioneersHub/conference-portal/tree/main/talks/templatetags):

| Module            | Provides                                                                                   |
| ----------------- | ------------------------------------------------------------------------------------------ |
| `nav_tags.py`     | `{% bottom_nav %}`: the mobile tab bar (see [Responsive layout](#responsive-layout)).      |
| `svg_tags.py`     | `{% svg name css_class %}`: inline an SVG icon (see above).                                |
| `rating_tags.py`  | `{% star_rating average count %}`: render filled, half, and empty stars from the star SVG. |
| `saved_tags.py`   | `{{ talk.pk\|is_in:saved_talk_ids }}`: set-membership filter for the saved-talk highlight. |
| `stat_tags.py`    | `{% stat_card title value %}`: an inclusion tag rendering a dashboard stat card.           |
| `highlight.py`    | `{{ value\|highlight:query }}`: wrap matched search terms in `<mark>`.                     |
| `time_filters.py` | `{{ seconds\|format_seconds }}`: format a second count as `H:MM:SS` or `MM:SS`.            |
