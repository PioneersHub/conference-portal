"""Tests for :class:`TalkImageGenerator` image generation."""

# ruff: noqa: D102, PLR2004
# cspell:ignore getextrema IDAT

from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest
from django.db import transaction
from model_bakery import baker
from PIL import Image

from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.images import (
    _AVATAR_SS_FACTOR,
    _DESIGN_WIDTH,
    _EMOJI_TIMEOUT_SECONDS,
    _FONT_SIZE_SUBTITLE,
    _FONT_SIZE_TITLE,
    _MAX_EMOJI_BYTES,
    _OUTPUT_HEIGHT,
    _OUTPUT_WIDTH,
    TalkImageGenerator,
    _fetch_emoji,
)
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import Speaker, Talk


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    import respx
    from pytest_django import Settings


class TestResolveFontPath:
    """Tests for ``TalkImageGenerator._resolve_font_path``."""

    def test_returns_the_configured_file(self, tmp_path: Path, settings: Settings) -> None:
        font_file = tmp_path / "Custom.ttf"
        font_file.touch()
        settings.TALK_CARD_FONT = str(font_file)

        assert TalkImageGenerator._resolve_font_path() == str(font_file)

    def test_a_missing_file_says_how_to_get_it(self, tmp_path: Path, settings: Settings) -> None:
        """No search by font name: a different font on the host would draw a different card."""
        settings.TALK_CARD_FONT = str(tmp_path / "missing.ttf")

        with pytest.raises(FileNotFoundError, match="fetch-card-font"):
            TalkImageGenerator._resolve_font_path()

    def test_a_directory_is_not_a_font(self, tmp_path: Path, settings: Settings) -> None:
        settings.TALK_CARD_FONT = str(tmp_path)

        with pytest.raises(FileNotFoundError):
            TalkImageGenerator._resolve_font_path()


class TestProcessSpeakerPhoto:
    """Tests for ``TalkImageGenerator._process_speaker_photo``."""

    @staticmethod
    def _make_photo(size: tuple[int, int] = (400, 400), mode: str = "RGB") -> Image.Image:
        """Create a simple solid-colour test image."""
        return Image.new(mode, size, (100, 150, 200))

    def test_returns_rgba_with_correct_size(self) -> None:
        photo = self._make_photo()
        result = TalkImageGenerator._process_speaker_photo(photo, size=200)

        assert result.mode == "RGBA"
        assert result.size == (200, 200)

    def test_circle_mask_is_antialiased(self) -> None:
        """Edge pixels should have intermediate alpha values (not just 0/255)."""
        photo = self._make_photo(size=(800, 800))
        result = TalkImageGenerator._process_speaker_photo(photo, size=200)
        alpha_band = result.split()[3]
        unique_alpha = set(alpha_band.get_flattened_data())

        # A supersampled mask produces intermediate values at the edge.
        assert len(unique_alpha) > 2, (
            f"Expected anti-aliased alpha with intermediate values, got only {unique_alpha}"
        )

    def test_corner_pixel_is_fully_transparent(self) -> None:
        """Pixels outside the circle must be fully transparent."""
        photo = self._make_photo(size=(400, 400))
        result = TalkImageGenerator._process_speaker_photo(photo, size=200)
        pixel = result.getpixel((0, 0))
        assert isinstance(pixel, tuple)
        _r, _g, _b, a = pixel
        assert a == 0

    def test_transparent_avatar_gets_white_background(self) -> None:
        """RGBA inputs with transparency should be flattened onto white."""
        # Create a fully transparent image so the background fill is visible.
        photo = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
        result = TalkImageGenerator._process_speaker_photo(photo, size=200)
        # The center pixel should show the white background fill.
        pixel = result.getpixel((100, 100))
        assert isinstance(pixel, tuple)
        r, g, b, a = pixel
        assert (r, g, b) == (255, 255, 255)
        assert a == 255

    def test_handles_rgba_input(self) -> None:
        photo = self._make_photo(mode="RGBA")
        result = TalkImageGenerator._process_speaker_photo(photo, size=100)

        assert result.mode == "RGBA"
        assert result.size == (100, 100)

    def test_center_pixel_is_opaque(self) -> None:
        photo = self._make_photo()
        result = TalkImageGenerator._process_speaker_photo(photo, size=200)
        pixel = result.getpixel((100, 100))
        assert isinstance(pixel, tuple)
        _, _, _, a = pixel

        assert a == 255

    def test_supersample_factor_used(self) -> None:
        """The mask should be built at _AVATAR_SS_FACTOR times the target size."""
        assert _AVATAR_SS_FACTOR >= 2, "Supersample factor should be >= 2"


class TestScaleAwareLayout:
    """Verify that scale-dependent helpers produce proportional results."""

    def test_load_fonts_scales_sizes(self) -> None:
        """A template twice as wide is drawn with text twice as large."""
        normal = TalkImageGenerator._load_fonts()
        double = TalkImageGenerator._load_fonts(2.0)

        assert normal["title"].size == _FONT_SIZE_TITLE
        assert normal["subtitle"].size == _FONT_SIZE_SUBTITLE
        assert {name: font.size for name, font in double.items()} == {
            name: font.size * 2 for name, font in normal.items()
        }

    def test_design_width_matches_output_width(self) -> None:
        """Output width should equal the design-time baseline."""
        assert _OUTPUT_WIDTH == _DESIGN_WIDTH
        assert _OUTPUT_HEIGHT == 1080


def _png(image: Image.Image) -> bytes:
    """Return *image* encoded as PNG."""
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


@pytest.mark.django_db
class TestGenerate:
    """``TalkImageGenerator.generate`` draws a whole card and stores it on the talk."""

    AVATAR_URL = "https://cdn.example.com/ada.png"
    BACKGROUND = (255, 255, 255)
    # The middle of a lone avatar: its margin plus half of the half-height square it fills.
    AVATAR_CENTER = (40 + 270, 50 + 270)

    @pytest.fixture(autouse=True)
    def _media(self, tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        """Use an empty media folder, and serve the avatar from memory so nothing is fetched."""
        settings.MEDIA_ROOT = tmp_path
        settings.AVATAR_CACHE_DIR = tmp_path / "private"
        photo = _png(Image.new("RGB", (300, 300), (255, 0, 0)))
        monkeypatch.setattr(
            "talks.management.commands._pretalx.avatars.AVATAR_CACHE", {self.AVATAR_URL: photo}
        )

    def _template(self, tmp_path: Path, scale: int = 1) -> None:
        folder = tmp_path / "social_card_templates" / "cards"
        folder.mkdir(parents=True)
        size = (_OUTPUT_WIDTH * scale, _OUTPUT_HEIGHT * scale)
        Image.new("RGBA", size, (*self.BACKGROUND, 255)).save(folder / "social-card-blue.png")

    def _talk(self) -> Talk:
        talk: Talk = baker.make(
            Talk,
            event__slug="cards",
            title="Small snakes",
            pretalx_link="https://pretalx.com/cards/talk/ABC123/",
        )
        talk.speakers.add(baker.make(Speaker, name="Ada", avatar=self.AVATAR_URL))
        return talk

    @staticmethod
    def _ctx(**overrides: Any) -> ImportContext:
        return ImportContext(
            verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None, **overrides
        )

    @pytest.mark.parametrize("scale", [1, 2])
    def test_draws_every_part_and_saves_the_card(self, tmp_path: Path, scale: int) -> None:
        """Title, names and photo are drawn, at the same size for any template width."""
        self._template(tmp_path, scale)
        talk = self._talk()

        card = TalkImageGenerator().generate(talk, self._ctx())

        assert card.size == (_OUTPUT_WIDTH, _OUTPUT_HEIGHT)
        assert card.getpixel(self.AVATAR_CENTER) == (255, 0, 0)
        for part, box in {
            "title": (0, 800, _OUTPUT_WIDTH, 910),
            "speaker names": (0, 960, _OUTPUT_WIDTH, 1030),
        }.items():
            assert card.crop(box).convert("L").getextrema() != (255, 255), f"{part} not drawn"
        talk.refresh_from_db()
        with Image.open(talk.image.path) as saved:
            assert (saved.format, saved.size) == ("WEBP", (_OUTPUT_WIDTH, _OUTPUT_HEIGHT))

    def test_no_avatars_leaves_the_photo_out(self, tmp_path: Path) -> None:
        """--no-avatars draws the card without the speaker photo."""
        self._template(tmp_path)

        card = TalkImageGenerator().generate(self._talk(), self._ctx(no_avatars=True))

        assert card.getpixel(self.AVATAR_CENTER) == self.BACKGROUND

    def test_a_damaged_photo_does_not_break_the_card(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A photo cut off halfway opens fine and only fails when decoded; it is left out."""
        whole = _png(Image.effect_noise((300, 300), 50))
        monkeypatch.setattr(
            "talks.management.commands._pretalx.avatars.AVATAR_CACHE",
            {self.AVATAR_URL: whole[: len(whole) // 2]},
        )
        self._template(tmp_path)

        card = TalkImageGenerator().generate(self._talk(), self._ctx())

        assert card.getpixel(self.AVATAR_CENTER) == self.BACKGROUND

    def test_without_a_template_it_raises(self) -> None:
        """There is nothing to draw on, and the caller has to know."""
        generator, talk, ctx = TalkImageGenerator(), self._talk(), self._ctx()

        with pytest.raises(FileNotFoundError, match="No template PNGs"):
            generator.generate(talk, ctx)


@pytest.mark.django_db
class TestSaveReplacesThePreviousCard:
    """A rebuilt card replaces the old file instead of leaving it behind."""

    def test_old_file_is_deleted(
        self,
        tmp_path: Path,
        settings: Settings,
        django_capture_on_commit_callbacks: Callable[..., Any],
    ) -> None:
        settings.MEDIA_ROOT = tmp_path
        talk = baker.make(Talk, event__slug="cards")
        ctx = ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None)
        card = Image.new("RGB", (8, 8))

        with django_capture_on_commit_callbacks(execute=True):
            TalkImageGenerator._save_image_to_talk(talk, card, "jpeg", ctx)
            TalkImageGenerator._save_image_to_talk(talk, card, "jpeg", ctx)

        cards = list((tmp_path / "talk_images" / "cards").iterdir())
        assert cards == [Path(talk.image.path)]

    def test_old_file_survives_a_rollback(self, tmp_path: Path, settings: Settings) -> None:
        settings.MEDIA_ROOT = tmp_path
        talk = baker.make(Talk, event__slug="cards")
        ctx = ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None)
        card = Image.new("RGB", (8, 8))
        TalkImageGenerator._save_image_to_talk(talk, card, "jpeg", ctx)
        old_path = Path(talk.image.path)

        def rebuild_then_fail() -> None:
            with transaction.atomic():
                TalkImageGenerator._save_image_to_talk(talk, card, "jpeg", ctx)
                raise RuntimeError

        with pytest.raises(RuntimeError):
            rebuild_then_fail()

        talk.refresh_from_db()
        assert Path(talk.image.path) == old_path
        assert old_path.exists()

    def test_only_the_image_is_written(self, tmp_path: Path, settings: Settings) -> None:
        settings.MEDIA_ROOT = tmp_path
        talk = baker.make(Talk, event__slug="cards", title="Old title")
        Talk.objects.filter(pk=talk.pk).update(title="Edited in the admin")
        ctx = ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None)

        TalkImageGenerator._save_image_to_talk(talk, Image.new("RGB", (8, 8)), "jpeg", ctx)

        talk.refresh_from_db()
        assert talk.title == "Edited in the admin"
        assert talk.image

    def test_custom_upload_is_not_deleted_on_rebuild(
        self,
        tmp_path: Path,
        settings: Settings,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        """Rebuilding an unlocked talk must not delete a pre-existing custom-named upload."""
        settings.MEDIA_ROOT = tmp_path
        custom_dir = tmp_path / "talk_images" / "cards"
        custom_dir.mkdir(parents=True)
        custom_file = custom_dir / "custom_banner.png"
        custom_file.write_bytes(b"custom-image-bytes")

        talk = baker.make(Talk, event__slug="cards", image="talk_images/cards/custom_banner.png")
        ctx = ImportContext(verbosity=VerbosityLevel.NORMAL, log_fn=lambda *_args, **_kw: None)

        with django_capture_on_commit_callbacks(execute=True):
            TalkImageGenerator._save_image_to_talk(talk, Image.new("RGB", (8, 8)), "jpeg", ctx)

        assert custom_file.exists()
        assert Path(talk.image.path).exists()


class TestEmojiInTitles:
    """Emoji images come from a CDN, which must never hang or break the card."""

    TITLE = "Snakes 🐍 everywhere: a 🐍 talk about many small snakes"

    @pytest.fixture(autouse=True)
    def _empty_emoji_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("talks.management.commands._pretalx.images._EMOJI_IMAGES", {})

    def _draw(self) -> Image.Image:
        canvas = Image.new("RGB", (_DESIGN_WIDTH, 1080))
        TalkImageGenerator()._draw_title_block(
            canvas=canvas,
            title=self.TITLE,
            fonts=TalkImageGenerator._load_fonts(),
            full_width=_DESIGN_WIDTH - 120,
        )
        return canvas

    def test_a_stalled_cdn_is_asked_once_with_a_timeout(self, httpx2_mock: respx.Router) -> None:
        """The title wrap measures every word, but a failed emoji is fetched only once per card."""
        stalled = httpx2.ReadTimeout("stalled")
        route = httpx2_mock.get(host="emojicdn.elk.sh").mock(side_effect=stalled)

        canvas = self._draw()

        assert canvas.getbbox() is not None
        assert route.call_count == 1
        timeout = route.calls.last.request.extensions["timeout"]
        assert timeout["read"] == _EMOJI_TIMEOUT_SECONDS

    def test_a_fetched_emoji_is_drawn_and_reused_by_the_next_card(
        self, httpx2_mock: respx.Router
    ) -> None:
        """One download serves every word of this card and every later card in the process."""
        png = BytesIO()
        Image.new("RGBA", (72, 72), (255, 0, 0, 255)).save(png, "PNG")
        route = httpx2_mock.get(host="emojicdn.elk.sh").respond(content=png.getvalue())

        first = self._draw()
        self._draw()

        assert route.call_count == 1
        colors = first.getcolors(maxcolors=1 << 24) or []
        assert any(rgb == (255, 0, 0) for _, rgb in colors), "the emoji image was not drawn"

    @pytest.mark.parametrize(
        "response",
        [httpx.Response(404), httpx.Response(200, content=b"Service unavailable, try later")],
    )
    def test_a_missing_or_broken_image_falls_back_to_the_glyph(
        self, httpx2_mock: respx.Router, response: httpx.Response
    ) -> None:
        """A 404 or a body that is not an image gives a card with the font's own glyph."""
        httpx2_mock.get(host="emojicdn.elk.sh").mock(return_value=response)

        canvas = self._draw()

        assert canvas.getbbox() is not None

    def test_an_oversized_body_is_not_read_past_the_cap(self, httpx2_mock: respx.Router) -> None:
        """
        The download stops soon after the cap, so a huge body is never held in memory.

        The body has no Content-Length, as a chunked response would not, so only the reading loop
        can stop it.
        """
        chunk = b"x" * (64 * 1024)
        sent: list[int] = []

        def body() -> Iterator[bytes]:
            for _ in range(100):
                sent.append(len(chunk))
                yield chunk

        httpx2_mock.get(host="emojicdn.elk.sh").mock(
            return_value=httpx.Response(200, content=body())
        )

        assert _fetch_emoji("🐍") is None
        assert sum(sent) <= _MAX_EMOJI_BYTES + len(chunk)

    def test_an_oversized_or_bomb_image_is_not_used(
        self, httpx2_mock: respx.Router, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A huge body, or an image Pillow refuses as a bomb, falls back to the glyph."""
        png = BytesIO()
        Image.new("RGBA", (72, 72), (255, 0, 0, 255)).save(png, "PNG")
        httpx2_mock.get(host="emojicdn.elk.sh").mock(
            side_effect=[
                httpx.Response(200, content=b"x" * (_MAX_EMOJI_BYTES + 1)),
                httpx.Response(200, content=png.getvalue()),
            ],
        )
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)  # so 72 x 72 counts as a bomb

        assert _fetch_emoji("🐍") is None
        assert _fetch_emoji("🐍") is None

    def test_a_damaged_png_is_not_used(self, httpx2_mock: respx.Router) -> None:
        """Pillow raises SyntaxError for a PNG with a bad checksum, which must not escape."""
        png = bytearray(_png(Image.new("RGBA", (72, 72), (255, 0, 0, 255))))
        png[png.index(b"IDAT") + 6] ^= 0xFF
        httpx2_mock.get(host="emojicdn.elk.sh").respond(content=bytes(png))

        assert _fetch_emoji("🐍") is None
