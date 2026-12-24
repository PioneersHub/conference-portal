"""
Our own copies of the speaker photos.

Pretalx deletes the old file when it replaces a photo, or all of them when it changes their format,
and a link to it is then dead. So the pages show a copy from our server and use the Pretalx link
only until there is one. The copy is small: the pages show photos at 96 pixels at most.
"""

import hashlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from threading import Lock
from typing import TYPE_CHECKING

from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, ImageOps

from events.models import Event
from talks.management.commands._pretalx.avatars import (
    PHOTO_FORMATS,
    download_avatar_bytes_sync,
    forget_avatar,
    get_avatar_cache_dir,
    get_cached_avatar_bytes,
)

# Importing images also sets the limit on the pixels Pillow decodes (Image.MAX_IMAGE_PIXELS).
from talks.management.commands._pretalx.images import clear_generated_card, is_generated_card_name
from talks.management.commands._pretalx.speakers import (
    collect_speakers_from_submissions,
    stored_avatar,
)
from talks.models import Speaker, Talk


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from talks.management.commands._pretalx.context import ImportContext
    from talks.management.commands._pretalx.images import TalkImageGenerator
    from talks.management.commands._pretalx.pretalx_models import Submission


#: Longest side of a copy in pixels. Enough for a sharp photo on a high-resolution screen.
_MAX_SIDE = 512
_WEBP_QUALITY = 85
_PARALLEL_DOWNLOADS = 8
#: Decoding a photo can need several hundred megabytes, so the download threads take turns.
_ONE_DECODE_AT_A_TIME = Lock()


@dataclass(frozen=True)
class PhotoCounts:
    """What one run of :func:`copy_speaker_photos` did."""

    copied: int = 0
    removed: int = 0
    failed: int = 0
    unchanged: int = 0

    def __str__(self) -> str:
        """Return the counts as one line for the command output."""
        return (
            f"{self.copied} copied, {self.removed} removed, {self.failed} failed, "
            f"{self.unchanged} unchanged"
        )


def copy_speaker_photos(speakers: Iterable[Speaker], *, force: bool = False) -> PhotoCounts:
    """
    Make sure we have a copy of each speaker's photo, and none for a speaker without one.

    Only missing or outdated copies are downloaded. With *force*, all of them are, for a link whose
    picture changed while the link stayed the same. A copy is never removed because a download
    failed: that is the case it exists for.
    """
    counts: Counter[str] = Counter()
    due: list[Speaker] = []
    for speaker in speakers:
        if not speaker.avatar:
            # Whoever takes their photo off Pretalx does not want us to keep showing or storing it.
            counts["removed" if speaker.photo and _store(speaker, None) else "unchanged"] += 1
        elif force or not _has_copy(speaker):
            due.append(speaker)
        else:
            counts["unchanged"] += 1

    # The threads only download and shrink. Every database query stays in this thread.
    fetch = partial(_fetch_small_photo, use_cache=not force)
    with ThreadPoolExecutor(_PARALLEL_DOWNLOADS) as pool:
        for speaker, data in zip(due, pool.map(fetch, [s.avatar for s in due]), strict=True):
            counts["copied" if data is not None and _store(speaker, data) else "failed"] += 1
    return PhotoCounts(**counts)


def refresh_photo_links(
    event: Event,
    submissions: Sequence[Submission],
    *,
    dry_run: bool = False,
) -> list[Speaker]:
    """
    Take over the photo links Pretalx has now for *event*'s speakers, and return who changed.

    Writes nothing but the link, unlike a full import: a speaker is one row for all events, and the
    import of an old event would replace the biography the current event shows. For the same reason
    a speaker who is also in a newer event is left alone: that event's photo is the current one.
    """
    from_pretalx = collect_speakers_from_submissions(submissions)
    speakers = (
        Speaker.objects.filter(talks__event=event, pretalx_id__in=from_pretalx)
        .exclude(talks__event__in=_newer_events(event))
        .distinct()
    )
    changed = []
    for speaker in speakers:
        link = stored_avatar(from_pretalx[speaker.pretalx_id])
        if link == speaker.avatar:
            continue
        speaker.avatar = link
        if not dry_run:
            speaker.save(update_fields=["avatar"])
        changed.append(speaker)
    return changed


def redraw_cards(
    speakers: Sequence[Speaker],
    generator: TalkImageGenerator,
    ctx: ImportContext,
) -> int:
    """
    Redraw the social cards that show one of *speakers*, and return how many could not be drawn.

    A card that cannot be drawn is cleared, so the old photo does not stay online. The next import
    of the event draws it.
    """
    failed = 0
    for talk in Talk.objects.filter(speakers__in=speakers, image_locked=False).distinct():
        if not is_generated_card_name(talk.image.name or ""):
            continue
        try:
            generator.generate(talk, ctx)
        except Exception:  # noqa: BLE001  # a broken template or font must not stop the others
            clear_generated_card(talk)
            failed += 1
    return failed


def _newer_events(event: Event) -> list[int]:
    """
    Return the ids of the Pretalx events after *event*: by year, then in the order they were added.

    An event without a Pretalx URL is never refreshed, so it has no say in which link is current.
    """
    current = (event.year or 0, event.pk)
    events = Event.objects.exclude(pretalx_url="").values_list("pk", "year")
    return [pk for pk, year in events if (year or 0, pk) > current]


def _has_copy(speaker: Speaker) -> bool:
    """Return True if the copy is up to date and its file is really there."""
    name = speaker.photo.name or ""
    return speaker.has_current_photo and speaker.photo.storage.exists(name)


def _fetch_small_photo(url: str, *, use_cache: bool) -> bytes | None:
    """Return the photo behind *url*, ready to store, or None when there is no usable image."""
    data = get_cached_avatar_bytes(get_avatar_cache_dir(), url) if use_cache else None
    if data is None:
        data = download_avatar_bytes_sync(url)
    if data is None:
        return None
    with _ONE_DECODE_AT_A_TIME:
        return _shrink(data)


def _shrink(data: bytes) -> bytes | None:
    """
    Return *data* as a small WebP image, or None if Pillow cannot read it.

    Only the pixels are kept. A photo from a phone can hold the place where it was taken.
    """
    try:
        with Image.open(BytesIO(data), formats=PHOTO_FORMATS) as original:
            upright = ImageOps.exif_transpose(original)
            photo = upright.convert("RGBA" if upright.has_transparency_data else "RGB")
        photo.thumbnail((_MAX_SIDE, _MAX_SIDE), Image.Resampling.LANCZOS)
        clean = Image.new(photo.mode, photo.size)
        clean.paste(photo)
        buffer = BytesIO()
        clean.save(buffer, "WEBP", quality=_WEBP_QUALITY)
    except Exception:  # noqa: BLE001  # Pillow raises many unrelated types for bad input
        return None
    return buffer.getvalue()


def _store(speaker: Speaker, data: bytes | None) -> bool:
    """
    Store *data* as the copy of *speaker*'s photo, or remove the copy when it is None.

    Returns False when the row changed during the download. Then the picture is no longer the right
    one, or an import running at the same time has stored it, and the file written here is dropped.
    """
    storage = speaker.photo.storage
    old_name = speaker.photo.name or ""
    new_name = ""
    if data is not None:
        stem = hashlib.sha256(speaker.avatar.encode()).hexdigest()[:32]
        speaker.photo.save(f"{stem}.webp", ContentFile(data), save=False)
        new_name = speaker.photo.name or ""
    source = speaker.avatar if new_name else ""
    row = Speaker.objects.filter(pk=speaker.pk, avatar=speaker.avatar, photo=old_name)
    saved = bool(row.update(photo=new_name, photo_source=source))
    if saved:
        forget_avatar(speaker.photo_source)
        speaker.photo, speaker.photo_source = new_name, source
    unused = old_name if saved else new_name
    # A file that was lost comes back under its old name. Once saved it is in use, not left over.
    if unused and not (saved and new_name == old_name):
        transaction.on_commit(lambda: storage.delete(unused))
    return saved
