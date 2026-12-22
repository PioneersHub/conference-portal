"""
Management command for updating the video links with rough cuts from Vimeo.

Assumes the video name is in the format {pretalx_id}{SEPARATOR}{title}. Only talks of one event are
matched (``--event-slug``, default ``DEFAULT_EVENT``), and a link that is already set is kept unless
``--overwrite`` is passed, since it may have been set by hand.
"""

from itertools import chain
from typing import TYPE_CHECKING, Any

import httpx2
from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser
from django.db import transaction

from talks.management.commands._event_scope import resolve_event
from talks.models import Talk
from talks.utils import pretalx_code_q


if TYPE_CHECKING:
    from events.models import Event


SEPARATOR = "-"

# Seconds to wait on one page of a Vimeo folder listing. Stated rather than left to the client's
# default, so the command's worst case is bounded by something written down here.
VIMEO_TIMEOUT = 30


class Command(BaseCommand):
    """Update video links with rough cuts from Vimeo."""

    help = "Update video links with rough cuts from Vimeo."

    def add_arguments(self, parser: CommandParser) -> None:
        """Add command line arguments."""
        parser.add_argument(
            "--vimeo-access-token",
            type=str,
            default=settings.VIMEO_ACCESS_TOKEN,
            help="Vimeo access token",
        )
        parser.add_argument(
            "--vimeo-project-ids",
            type=str,
            default=settings.VIMEO_PROJECT_IDS,
            help="Vimeo project IDS (comma-separated)",
        )
        parser.add_argument(
            "--event-slug",
            type=str,
            default=getattr(settings, "DEFAULT_EVENT", ""),
            help="Only update talks of this event (default: DEFAULT_EVENT). Pass an empty "
            "string to match talks of every event.",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Replace video links that are already set, instead of keeping them",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Perform a dry run without making database changes",
        )

    def fetch_single_folder(self, access_token: str, project_id: str) -> dict[str, str]:
        """
        Fetch information about all videos inside a single Vimeo folder.

        Returns a map between the video names and their embed URL. A video without one (still being
        uploaded, or not embeddable) is left out: with ``--overwrite`` the empty value replaced the
        link the talk already had.
        """
        url = f"https://api.vimeo.com/me/projects/{project_id}/videos"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        params: dict[str, str | int] = {
            "fields": "name,player_embed_url",
            "per_page": 100,
            "page": 1,
        }
        videos: list[dict[str, str | None]] = []
        while True:
            response = httpx2.get(url, headers=headers, params=params, timeout=VIMEO_TIMEOUT)
            response.raise_for_status()
            payload = response.json()
            videos.extend(payload.get("data", []))
            if not payload.get("paging", {}).get("next"):
                break
            params["page"] = int(params["page"]) + 1
        self.stdout.write(f"Fetched {len(videos)} videos from folder {project_id}")
        embeds: dict[str, str] = {}
        for video in videos:
            name, embed_url = video.get("name") or "", video.get("player_embed_url")
            if embed_url:
                embeds[name] = embed_url
            else:
                self.stdout.write(self.style.WARNING(f"No embed URL yet, skipped: {name}"))
        return embeds

    def fetch_vimeo_data(self, access_token: str, project_ids: list[str]) -> dict[str, str]:
        """Fetch video data from Vimeo."""
        return dict(
            chain.from_iterable(
                self.fetch_single_folder(access_token, project_id.strip()).items()
                for project_id in project_ids
            ),
        )

    def update_video_links(
        self,
        vimeo_data: dict[str, str],
        event: Event | None = None,
        *,
        overwrite: bool = False,
    ) -> None:
        """
        Point each talk of *event* named in *vimeo_data* at its Vimeo recording.

        A talk that already has a different link keeps it unless *overwrite* is set. That link may
        have been set by hand, for example to a better cut, and a re-run must not undo it.
        """
        for name, video_link in vimeo_data.items():
            pretalx_id = name.split(SEPARATOR)[0].strip()
            if not pretalx_id:
                continue
            talk = self._find_talk(pretalx_id, event)
            if talk is None:
                self.stdout.write(
                    self.style.WARNING(f"Talk not found for pretalx ID: {pretalx_id}"),
                )
            elif talk.video_link == video_link:
                continue
            elif talk.video_link and not overwrite:
                self.stdout.write(
                    self.style.NOTICE(
                        f"Keeping existing link on talk: {talk.title} (--overwrite replaces it)",
                    ),
                )
            else:
                talk.video_link = video_link
                talk.video_start_time = 0
                self.stdout.write(self.style.NOTICE(f"Updating talk: {talk.title}"))
                talk.save(update_fields=["video_link", "video_start_time", "updated_at"])

    def _find_talk(self, pretalx_id: str, event: Event | None = None) -> Talk | None:
        """
        Return the unique talk whose Pretalx code equals *pretalx_id*, or None.

        Matches the stored ``Talk.pretalx_code`` case-insensitively through ``pretalx_code_q``, as
        every other lookup does, so the unique index serves it. A substring match on the link would
        let a short code (e.g. "ABC") clobber the recording link of a talk whose code merely starts
        with it ("ABCDEF"). With an *event*, only its talks are candidates, and the unique
        constraint allows one. Without one, the same code can exist in several events: then we skip
        rather than overwrite an arbitrary talk.
        """
        talks = Talk.objects.filter(pretalx_code_q(pretalx_id))
        if event is not None:
            talks = talks.filter(event=event)
        candidates = list(talks[:2])
        if len(candidates) > 1:
            self.stdout.write(
                self.style.WARNING(
                    f"Multiple talks match pretalx ID {pretalx_id}; skipping to avoid clobbering.",
                ),
            )
            return None
        return candidates[0] if candidates else None

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: ARG002
        """
        Fetch the Vimeo folders, then point each matching talk at its recording.

        The fetch happens outside the transaction. It walks every configured folder a page at a
        time, so with a slow or paginated Vimeo it can run for minutes, and running it inside the
        transaction held one open for that whole time against a database that is also serving the
        site. Nothing is written before the fetch finishes anyway, so there is nothing for the
        transaction to protect until then. The writes that follow keep it: they are all-or-nothing.
        """
        vimeo_access_token = options["vimeo_access_token"]
        vimeo_project_ids = options["vimeo_project_ids"]
        dry_run = options.get("dry_run", False)
        event = resolve_event(options.get("event_slug", ""))
        scope = f"event '{event.slug}'" if event else "all events"
        self.stdout.write(f"Matching talks of {scope}")

        try:
            if dry_run:
                self.stdout.write(self.style.NOTICE("DRY RUN: No database changes will be made"))

            vimeo_data = self.fetch_vimeo_data(vimeo_access_token, vimeo_project_ids.split(","))
            self.stdout.write(f"Found {len(vimeo_data)} videos")

            if dry_run:
                self.stdout.write(self.style.SUCCESS("Dry run completed"))
                return

            with transaction.atomic():
                self.update_video_links(
                    vimeo_data,
                    event,
                    overwrite=options.get("overwrite", False),
                )
            self.stdout.write(self.style.SUCCESS("Successfully updated video links"))

        except Exception as e:
            self.stderr.write(self.style.ERROR(f"Command failed: {e!s}"))
            raise
