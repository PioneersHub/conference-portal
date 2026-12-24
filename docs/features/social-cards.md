---
icon: lucide/image
---

# Social cards

Every talk gets an auto-generated social card: a 1920x1080 image built from a per-event template,
the talk title, speaker avatars, the speaker names, and the Pretalx code. The card is what shows up
as the talk's image on the list, schedule, and detail pages, and as the preview when a talk link is
shared.

Source:
[`talks/management/commands/_pretalx/images.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/management/commands/_pretalx/images.py)
(rendering) and
[`talks/management/commands/_pretalx/avatars.py`](https://github.com/PioneersHub/conference-portal/blob/main/talks/management/commands/_pretalx/avatars.py)
(avatar download and cache). Cards are produced as part of the Pretalx sync; see
[Pretalx sync](../reference/pretalx-sync.md).

## What a card contains

The generator (`TalkImageGenerator`) assembles each card on top of a randomly chosen template PNG
for the event:

- **Speaker avatars**: up to four circular avatars laid out in the upper-left. One avatar fills a
    large square; two sit side by side; three or four form a 2x2 grid. Each photo is cropped square,
    flattened onto white (so avatars with transparency do not get black edges), and masked into a
    circle with supersampled anti-aliasing for a clean edge.
- **Title**: word-wrapped to fit the card width, up to five lines, anchored to the bottom of the
    safe area. Rendering goes through Pilmoji, so emoji in a title are drawn correctly.
- **Speaker names**: the formatted `speaker_names` string near the bottom.
- **Pretalx code**: the submission code in small text at the very bottom.

Layout constants are authored at a 1920-wide design resolution and scaled proportionally, so a
larger template renders an identical-looking card and is downscaled to 1920x1080 with Lanczos
resampling at the end.

## Templates and color schemes

Organizers can upload background PNG templates directly in Django Admin via the `SocialCardTemplate`
inline on an `Event`, optionally setting explicit 6-digit hex text colors (`title_color`,
`speaker_color`, `code_color`) per template. When active `SocialCardTemplate` rows exist for an
event, `TalkImageGenerator` chooses among them first.

If an event has no active `SocialCardTemplate` rows, the generator falls back to PNG files under
`MEDIA_ROOT/social_card_templates/<event-slug>/`. The filename then encodes a color scheme:
`social-card-<key>.png` maps to a built-in palette for `blue`, `darkblue`, `green`, `darkgreen`,
`orange`, `yellow`, and `grey`; any other filename uses all-white text. Reference sample templates
live in `assets/sample_media/social_card_templates/` so runtime `media/` stays untracked in Git.

Events can also upload a `default_talk_image` in Django Admin as a fallback for talks without a
generated or custom card. Setting `Talk.image_locked` (set automatically when an admin uploads a
custom image on a talk) prevents Pretalx syncs from overwriting that image.

!!! warning "An event needs at least one template PNG"

    Card generation raises `FileNotFoundError` when the event's template directory has no `.png` files.
    The Pretalx importer still imports the talks, without cards. At the end it reports how many cards
    failed and exits with an error, so that a cron job notices. Use `--skip-images` for an event without
    templates.

## Fonts

Text is drawn with Noto Sans, loaded from the file that `settings.TALK_CARD_FONT` names (default
`assets/fonts/NotoSans.ttf`). The app never searches the host for a font by name, because a
different font on a laptop or a CI runner would draw a different card. If the file is missing,
generation raises a `FileNotFoundError` that names the script to run.

[`scripts/fetch-card-font.sh`](https://github.com/PioneersHub/conference-portal/blob/main/scripts/fetch-card-font.sh)
downloads the font from a pinned commit and checks its SHA-256. The Docker build pins the same file,
so local development, CI, and production draw identical cards. The setup script runs it when
`DOWNLOAD_FONT` is `true` (the default), and the CI test jobs run it before pytest. Noto Sans is
chosen for its broad script and emoji coverage, so speaker names and titles in many languages render
without missing glyphs.

## Avatars: download, cap, and cache

Speaker avatar URLs come from Pretalx profile uploads, so the download is treated as semi-trusted
and bounded:

- **Byte cap**: each download is streamed and aborted past 10 MiB (`_MAX_AVATAR_BYTES`), and a
    response that advertises a larger `Content-Length` is rejected before the body is read. A failed
    or oversized download simply yields no avatar.
- **Time cap**: a download that takes longer than 60 seconds in total is given up.
- **Decode cap**: a photo of more than 50 megapixels is refused, so a small file that decompresses
    to a huge bitmap cannot exhaust memory. Pillow raises only above twice its `MAX_IMAGE_PIXELS`,
    which is therefore set to 25 million. The card is then drawn without that avatar.
- **Format**: only JPEG, PNG, WebP, GIF, and AVIF are opened.

Avatars are cached in two tiers to avoid re-downloading the same photo for every card: an in-memory
dict keyed by URL, and on-disk files in a private folder (`AVATAR_CACHE_DIR`, below the system's
temporary folder) named by the SHA-256 of the URL. The folder is not below `media/`, because the web
server hands out everything there and an original photo can hold the place where it was taken. The
file is deleted when the photo is replaced or removed. Before generation begins, the importer
prefetches every unique avatar URL for accepted and confirmed submissions concurrently (bounded to
eight connections) to warm both caches.

Before December 2026 these files were in `media/avatars/`. The portal does not use that folder any
more and does not delete it, so delete it by hand once after the update.

The `--no-avatars` flag on the import command skips avatar rendering entirely, producing cards with
just the title, speaker names, and code.

## Output formats

Cards are saved to the talk's `image` field. The format is chosen by the importer's `--image-format`
option, normalized by `_resolve_image_format`:

- **`webp`** (the default): saved at quality 82 with maximum compression effort.
- **`jpeg`** (also accepts `jpg`): saved at quality 88, optimized and progressive.

Any other value logs a warning and falls back to WebP. The saved file is named
`talk_<id>_<random>.<ext>`. The random part matters: the web server hands out media files without
asking the portal, so the address of a hidden talk's card must not be guessable. See
[`clear_hidden_cards`](../reference/management-commands.md#clear_hidden_cards) for an event that is
hidden again.

## When cards are generated and regenerated

Cards are produced during the Pretalx sync. A new talk always gets a card (unless `--skip-images` is
set). For an existing talk, the card is regenerated when any of these holds:

- The talk's title changed.
- `--force-images` was passed.
- A still-attached speaker's name or avatar changed earlier in the same run.
- The current image file is missing, or a template PNG for the event was touched on disk after the
    image's modification time (handy when you swap a template and want every card re-rendered).

The full set of triggers and the relevant import flags are documented in
[Pretalx sync](../reference/pretalx-sync.md).
