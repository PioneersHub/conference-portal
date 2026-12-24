"""Tests for our own copies of the speaker photos: which photo a page shows, copying, syncing."""

import time
from contextlib import nullcontext
from io import BytesIO, StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from model_bakery import baker
from PIL import Image

from events.models import Event
from talks.management.commands import sync_speaker_photos
from talks.management.commands._pretalx import images, photos
from talks.management.commands._pretalx.avatars import get_avatar_cache_dir, save_avatar_bytes
from talks.management.commands._pretalx.client import PretalxClient
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.mixins import ProcessingMixin
from talks.management.commands._pretalx.photos import copy_speaker_photos, refresh_photo_links
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import Speaker, Talk
from talks.tests._pretalx_factory import make_speaker, make_submission


if TYPE_CHECKING:
    from collections.abc import Callable

    from django.test.client import Client
    from pytest_django import DjangoCaptureOnCommitCallbacks, Settings

    from talks.management.commands._pretalx.pretalx_models import Submission


pytestmark = pytest.mark.django_db

OLD = "https://pretalx.example.com/media/avatars/ada.png"
NEW = "https://pretalx.example.com/media/avatars/ada.webp"
GPS_TAG = 0x8825


def _ctx(lines: list[str], **options: Any) -> ImportContext:
    """Return an import context that writes its messages to *lines*."""

    def log(
        message: str,
        verbosity: VerbosityLevel,
        min_level: VerbosityLevel,
        style: str | None = None,
    ) -> None:
        lines.append(message)

    return ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=log, **options)


def _image(size: tuple[int, int] = (900, 600), **save: Any) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, "JPEG", **save)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def web(tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Use an empty media folder, and return the files the fake internet serves, by address."""
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.AVATAR_CACHE_DIR = tmp_path / "private"
    files: dict[str, bytes] = {}
    monkeypatch.setattr(photos, "download_avatar_bytes_sync", files.get)
    monkeypatch.setattr(photos, "get_cached_avatar_bytes", lambda _folder, _url: None)
    return files


@pytest.fixture
def event() -> Event:
    """Return a public event of 2025 with a Pretalx address."""
    return Event.objects.create(
        name="PyCon 2025",
        slug="pycon-2025",
        year=2025,
        visibility=Event.Visibility.PUBLIC,
        pretalx_url="https://pretalx.example.com/pycon-2025",
    )


@pytest.fixture
def speaker(event: Event) -> Speaker:
    """Return a speaker with a talk at the event and a photo on Pretalx."""
    ada = baker.make(Speaker, name="Ada", biography="Now", pretalx_id="ADA", avatar=OLD, photo="")
    baker.make(Talk, event=event, title="Engines", image="").speakers.add(ada)
    return ada


def _submissions(avatar_url: str) -> list[Submission]:
    ada = make_speaker("ADA", "Ada (old name)", "Old biography", avatar_url)
    return [make_submission(speakers=[ada])]


class TestWhichPhotoIsShown:
    """The copy is shown while it matches the link, and the photo on Pretalx otherwise."""

    def test_without_a_copy_it_is_the_one_on_pretalx(self, speaker: Speaker) -> None:
        """Pretalx is the fallback."""
        assert speaker.photo_url == OLD

    def test_the_copy_wins(self, speaker: Speaker, web: dict[str, bytes]) -> None:
        """Once copied, no page asks Pretalx for the photo."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        assert speaker.photo_url == f"/media/{speaker.photo.name}"

    def test_a_new_link_wins_over_an_outdated_copy(
        self, speaker: Speaker, web: dict[str, bytes]
    ) -> None:
        """A new photo shows up at once, not only after the next copy."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        Speaker.objects.update(avatar=NEW)
        speaker.refresh_from_db()
        assert speaker.photo_url == NEW

    def test_a_removed_photo_is_not_shown(self, speaker: Speaker, web: dict[str, bytes]) -> None:
        """Someone who took their photo off Pretalx is not shown with our copy of it."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        Speaker.objects.update(avatar="")
        speaker.refresh_from_db()
        assert speaker.photo_url == ""

    def test_every_page_uses_the_copy(
        self, client: Client, admin_client: Client, speaker: Speaker, web: dict[str, bytes]
    ) -> None:
        """The directory, the profile, the talk and the admin list show our copy."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        talk = speaker.talks.get()
        pages = [
            client.get(reverse("speaker_list")),
            client.get(reverse("speaker_detail", args=[speaker.pk])),
            client.get(reverse("talk_detail", args=[talk.pk])),
            admin_client.get(reverse("admin:talks_speaker_changelist")),
        ]
        for page in pages:
            html = page.content.decode()
            assert f'src="{speaker.photo.url}"' in html
            assert OLD not in html


class TestCopy:
    """``copy_speaker_photos`` downloads what is missing and never loses a good copy."""

    def test_the_copy_is_small_and_holds_no_camera_data(
        self, speaker: Speaker, web: dict[str, bytes]
    ) -> None:
        """A phone photo can hold the place where it was taken; only the pixels are kept."""
        exif = Image.Exif()
        exif[GPS_TAG] = {1: "N", 2: (52.0, 30.0, 0.0)}
        exif[0x0112] = 6  # The camera was turned, so the stored pixels lie on their side.
        web[OLD] = _image((900, 600), exif=exif)
        assert str(copy_speaker_photos([speaker])) == "1 copied, 0 removed, 0 failed, 0 unchanged"
        speaker.refresh_from_db()
        with Image.open(speaker.photo.path) as copy:
            assert copy.format == "WEBP"
            assert copy.size == (341, 512)
            assert not copy.getexif()

    def test_a_current_copy_is_not_downloaded_again(
        self, speaker: Speaker, web: dict[str, bytes]
    ) -> None:
        """The link is dead by the second run, and the copy stays."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        web.clear()
        speaker.refresh_from_db()
        assert copy_speaker_photos([speaker]).unchanged == 1
        assert copy_speaker_photos([speaker], force=True).failed == 1
        speaker.refresh_from_db()
        assert default_storage.exists(str(speaker.photo.name))
        assert speaker.has_current_photo

    def test_a_lost_file_is_downloaded_again(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """The new file gets the name of the lost one, so it must not be cleaned up as the old."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        default_storage.delete(str(speaker.photo.name))
        with django_capture_on_commit_callbacks(execute=True):
            assert copy_speaker_photos([speaker]).copied == 1
        speaker.refresh_from_db()
        assert default_storage.exists(str(speaker.photo.name))

    def test_two_runs_at_once_leave_one_file(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """The run that saves second drops its own file, and the page keeps a photo that exists."""
        web[OLD] = _image()
        same_speaker = Speaker.objects.get()  # Loaded before the first run saves.
        with django_capture_on_commit_callbacks(execute=True):
            copy_speaker_photos([speaker])
            copy_speaker_photos([same_speaker])
        speaker.refresh_from_db()
        assert default_storage.listdir("speaker_photos")[1] == [
            str(speaker.photo.name).removeprefix("speaker_photos/")
        ]

    @pytest.mark.parametrize("again", ["new link", "force"])
    def test_a_replaced_copy_leaves_no_file_behind(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
        again: str,
    ) -> None:
        """The new file gets a new name, so browsers do not keep the old one, which is deleted."""
        web[OLD] = web[NEW] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        first = str(speaker.photo.name)
        if again == "new link":
            speaker.avatar = NEW
            speaker.save()
        with django_capture_on_commit_callbacks(execute=True):
            copy_speaker_photos([speaker], force=again == "force")
        speaker.refresh_from_db()
        assert speaker.photo.name != first
        assert default_storage.listdir("speaker_photos")[1] == [
            str(speaker.photo.name).removeprefix("speaker_photos/")
        ]

    @pytest.mark.parametrize("how", ["photo removed", "speaker deleted"])
    def test_our_copy_goes_with_the_photo_and_with_the_speaker(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
        how: str,
    ) -> None:
        """We keep no picture of someone who removed it, or who is gone."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        with django_capture_on_commit_callbacks(execute=True):
            if how == "photo removed":
                speaker.avatar = ""
                speaker.save()
                assert copy_speaker_photos([speaker]).removed == 1
            else:
                Speaker.objects.all().delete()
        assert default_storage.listdir("speaker_photos")[1] == []

    def test_a_photo_removed_during_the_download_does_not_come_back(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """The slower run writes the file under the name of the deleted one, and must drop it."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        still_with_photo = Speaker.objects.get()
        with django_capture_on_commit_callbacks(execute=True):
            Speaker.objects.update(avatar="")
            copy_speaker_photos(Speaker.objects.all())
            assert not Speaker.objects.get().photo
        with django_capture_on_commit_callbacks(execute=True):
            assert copy_speaker_photos([still_with_photo], force=True).failed == 1
        assert default_storage.listdir("speaker_photos")[1] == []

    def test_something_that_is_no_image_is_not_stored(
        self, speaker: Speaker, web: dict[str, bytes]
    ) -> None:
        """A server can answer with an error page and status 200."""
        web[OLD] = b"<html>Please log in</html>"
        assert copy_speaker_photos([speaker]).failed == 1
        speaker.refresh_from_db()
        assert speaker.photo_url == OLD

    def test_a_link_that_changed_during_the_download_is_not_overwritten(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    ) -> None:
        """An admin or an import can save a new link while the old photo is on its way."""
        web[OLD] = _image()
        Speaker.objects.update(avatar=NEW)  # *speaker* still holds the old link.
        with django_capture_on_commit_callbacks(execute=True):
            assert copy_speaker_photos([speaker]).failed == 1
        speaker.refresh_from_db()
        assert speaker.photo_url == NEW
        assert default_storage.listdir("speaker_photos")[1] == []

    @pytest.mark.parametrize("how", ["photo removed", "speaker deleted"])
    def test_the_original_is_private_and_goes_with_the_photo(
        self, speaker: Speaker, web: dict[str, bytes], settings: Settings, how: str
    ) -> None:
        """The import also keeps the unchanged download, which can name the place it was taken."""
        web[OLD] = _image()
        save_avatar_bytes(get_avatar_cache_dir(), OLD, web[OLD])
        copy_speaker_photos([speaker])
        public = [file for file in Path(settings.MEDIA_ROOT).rglob("*") if file.is_file()]
        assert len(public) == 1
        assert public[0].read_bytes() != web[OLD]
        if how == "photo removed":
            Speaker.objects.update(avatar="")
            copy_speaker_photos(Speaker.objects.all())
        else:
            Speaker.objects.all().delete()
        assert list(Path(settings.AVATAR_CACHE_DIR).iterdir()) == []

    def test_a_small_file_with_too_many_pixels_is_refused(self) -> None:
        """Pillow raises only above twice its limit, so the limit is half of what we accept."""
        buffer = BytesIO()
        Image.new("1", (7100, 7100)).save(buffer, "PNG")  # 50.4 megapixels in a few kilobytes
        assert photos._shrink(buffer.getvalue()) is None

    def test_photos_are_decoded_one_at_a_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Eight large photos decoded together would need the memory of all eight."""
        running, most = [0], [0]

        def _shrink(_data: bytes) -> bytes:
            running[0] += 1
            most[0] = max(most[0], running[0])
            time.sleep(0.01)
            running[0] -= 1
            return _image()

        monkeypatch.setattr(photos, "_shrink", _shrink)
        monkeypatch.setattr(photos, "download_avatar_bytes_sync", lambda _url: b"photo")
        copy_speaker_photos(baker.make(Speaker, avatar=OLD, photo="", _quantity=8))
        assert most == [1]


class TestRefreshLinks:
    """``refresh_photo_links`` takes over new links and nothing else."""

    def test_only_the_link_changes(self, event: Event, speaker: Speaker) -> None:
        """The biography and name of an old event do not replace the current ones."""
        assert refresh_photo_links(event, _submissions(NEW)) == [speaker]
        speaker.refresh_from_db()
        assert (speaker.avatar, speaker.name, speaker.biography) == (NEW, "Ada", "Now")
        assert refresh_photo_links(event, _submissions(NEW)) == []

    @pytest.mark.parametrize(
        ("year", "pretalx_url", "link"),
        [
            (2026, "https://pretalx.example.com/other", OLD),
            (2024, "https://pretalx.example.com/other", NEW),
            (2026, "", NEW),
        ],
    )
    def test_the_newest_event_decides(
        self, event: Event, speaker: Speaker, year: int, pretalx_url: str, link: str
    ) -> None:
        """The later event has the current photo, unless it is not on Pretalx and has no link."""
        other = Event.objects.create(name="Other", slug="other", year=year, pretalx_url=pretalx_url)
        baker.make(Talk, event=other).speakers.add(speaker)
        refresh_photo_links(event, _submissions(NEW))
        speaker.refresh_from_db()
        assert speaker.avatar == link


class TestSocialCards:
    """Cards show speaker photos too."""

    def test_a_dead_link_falls_back_to_the_copy(
        self, speaker: Speaker, web: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A redrawn card of a past event keeps its photo."""
        web[OLD] = _image()
        copy_speaker_photos([speaker])
        speaker.refresh_from_db()
        monkeypatch.setattr(images, "get_cached_avatar_bytes", lambda _folder, _url: None)
        monkeypatch.setattr(images, "download_avatar_bytes_sync", lambda _url: None)
        photo = images.TalkImageGenerator._download_speaker_photo(speaker)
        assert photo is not None
        assert photo.size == (512, 341)

    @pytest.mark.parametrize("works", [True, False])
    def test_a_card_is_redrawn_or_cleared(self, speaker: Speaker, *, works: bool) -> None:
        """An old photo does not stay online on a card, and an uploaded image is left alone."""
        talk = speaker.talks.get()
        card = f"talk_images/talk_{talk.pk}_a1b2c3d.webp"
        assert images.is_generated_card_name(card), "keep the name in step with the generator"
        Talk.objects.update(image=card)
        uploaded = baker.make(Talk, event=talk.event, image="talk_images/mine.png")
        uploaded.speakers.add(speaker)
        drawn: list[Talk] = []

        class Generator(images.TalkImageGenerator):
            def generate(self, talk: Talk, ctx: ImportContext) -> Image.Image:
                if not works:
                    raise FileNotFoundError
                drawn.append(talk)
                return Image.new("RGB", (1, 1))

        assert photos.redraw_cards([speaker], Generator(), _ctx([])) == (0 if works else 1)
        assert drawn == ([talk] if works else [])
        talk.refresh_from_db()
        uploaded.refresh_from_db()
        assert talk.image.name == (card if works else "")
        assert uploaded.image.name == "talk_images/mine.png"


class TestImport:
    """The normal import makes the copies for the speakers it imports."""

    @staticmethod
    def _run(**options: Any) -> list[str]:
        lines: list[str] = []
        ProcessingMixin._copy_speaker_photos(_submissions(OLD), _ctx(lines, **options))
        return lines

    def test_it_copies(self, speaker: Speaker, web: dict[str, bytes]) -> None:
        """So a photo is on our server right after the import that brought it."""
        web[OLD] = _image()
        assert self._run() == ["Speaker photos: 1 copied, 0 removed, 0 failed, 0 unchanged"]
        speaker.refresh_from_db()
        assert speaker.has_current_photo

    @pytest.mark.parametrize("flag", ["dry_run", "detect_only", "skip_images", "no_avatars"])
    def test_modes_without_images_download_nothing(
        self, speaker: Speaker, web: dict[str, bytes], flag: str
    ) -> None:
        """These modes promise to change nothing or to leave images alone."""
        web[OLD] = _image()
        assert self._run(**{flag: True}) == []
        speaker.refresh_from_db()
        assert not speaker.photo

    @pytest.mark.usefixtures("speaker")
    def test_a_full_disk_does_not_fail_the_import(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The talks are imported by then, and Pretalx still has the photo."""

        def fail(_speakers: object) -> None:
            msg = "No space left on device"
            raise OSError(msg)

        monkeypatch.setattr("talks.management.commands._pretalx.mixins.copy_speaker_photos", fail)
        assert self._run() == ["Copying speaker photos failed: No space left on device"]


class TestCommand:
    """``sync_speaker_photos`` refreshes the links and copies the photos."""

    @pytest.fixture
    def pretalx(self, monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
        """Return a function that sets what Pretalx answers; it returns the slugs asked for."""

        def answer(avatar_url: str = NEW, error: Exception | None = None) -> list[str]:
            asked: list[str] = []

            def submissions(_client: object, slug: str) -> list[Submission]:
                asked.append(slug)
                if error:
                    raise error
                return _submissions(avatar_url)

            monkeypatch.setattr(PretalxClient, "submissions", submissions)
            return asked

        return answer

    @staticmethod
    def _call(*args: str) -> str:
        out = StringIO()
        call_command("sync_speaker_photos", *args, stdout=out)
        return out.getvalue()

    @pytest.mark.parametrize("args", [(), ("--event-slug=pycon-2025",)])
    def test_a_dead_link_is_replaced_and_copied(
        self,
        speaker: Speaker,
        web: dict[str, bytes],
        pretalx: Callable[..., list[str]],
        args: tuple[str, ...],
    ) -> None:
        """Such a run repaired the photos of 2025: the old file is gone, the new one works."""
        web[NEW] = _image()
        asked = pretalx()
        output = self._call(*args)
        assert "pycon-2025: 1 photo links changed" in output
        assert "Speaker photos: 1 copied, 0 removed, 0 failed, 0 unchanged" in output
        assert asked == ["pycon-2025"]
        speaker.refresh_from_db()
        assert speaker.avatar == NEW
        assert speaker.has_current_photo

    def test_a_dry_run_changes_nothing(
        self, speaker: Speaker, web: dict[str, bytes], pretalx: Callable[..., list[str]]
    ) -> None:
        """It only counts."""
        web[NEW] = _image()
        pretalx()
        assert "pycon-2025: 1 photo links would change" in self._call("--dry-run")
        speaker.refresh_from_db()
        assert speaker.avatar == OLD
        assert not speaker.photo

    def test_without_refresh_pretalx_is_not_asked(
        self, speaker: Speaker, web: dict[str, bytes], pretalx: Callable[..., list[str]]
    ) -> None:
        """The stored links are enough to copy the photos."""
        web[OLD] = _image()
        asked = pretalx()
        self._call("--no-refresh")
        assert asked == []
        speaker.refresh_from_db()
        assert speaker.has_current_photo

    def test_a_failing_event_does_not_stop_the_copies_but_the_exit_status_tells(
        self, speaker: Speaker, web: dict[str, bytes], pretalx: Callable[..., list[str]]
    ) -> None:
        """A cron job only sees the exit status."""
        web[OLD] = _image()
        pretalx(error=RuntimeError("Pretalx is down"))
        with pytest.raises(CommandError, match=r"'pycon-2025': Pretalx is down"):
            self._call()
        speaker.refresh_from_db()
        assert speaker.has_current_photo

    @pytest.mark.usefixtures("speaker")
    def test_a_photo_that_cannot_be_copied_is_reported(
        self, pretalx: Callable[..., list[str]]
    ) -> None:
        """Nothing is served at the new link either."""
        pretalx()
        with pytest.raises(CommandError, match="1 photos could not be copied"):
            self._call()

    def test_an_event_without_pretalx_says_so(self) -> None:
        """Asked for by name, it is a mistake; in a run over all events it is skipped."""
        Event.objects.create(name="Meetup", slug="meetup")
        self._call()
        with pytest.raises(CommandError, match="the event has no Pretalx URL"):
            self._call("--event-slug=meetup")

    def test_it_waits_for_no_running_import(
        self, event: Event, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The import writes the same column."""
        monkeypatch.setattr(
            sync_speaker_photos, "event_import_lock", lambda _slug: nullcontext(enter_result=False)
        )
        with pytest.raises(CommandError, match="import of this event is running"):
            self._call(f"--event-slug={event.slug}")
