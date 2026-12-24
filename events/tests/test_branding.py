"""Tests for self-service Event branding uploads and generated icons."""

from http import HTTPStatus
from io import BytesIO
from typing import TYPE_CHECKING

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, override_settings
from model_bakery import baker
from PIL import Image

from event_talks.context_processors import branding
from events.admin import EventAdmin, SocialCardTemplateInline
from events.branding import (
    ALL_ICON_KEYS,
    PNG_ICON_SPECS,
    _square_rgba,
    event_media_icons,
    generate_event_icons,
    icon_storage_path,
    remove_event_icons,
)
from events.models import DEFAULT_THEME_COLOR, Event, SocialCardTemplate
from talks.management.commands._pretalx.context import ImportContext
from talks.management.commands._pretalx.images import (
    TalkImageGenerator,
    _parse_hex_rgb,
    latest_template_mtime,
)
from talks.management.commands._pretalx.types import VerbosityLevel
from talks.models import Talk


if TYPE_CHECKING:
    from pathlib import Path


def _make_png_bytes(width: int = 512, height: int = 512, color: str = "#123456") -> bytes:
    """Create an in-memory PNG image of the given dimensions."""
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.django_db
class TestEventBrandingGeneration:
    """Uploading an icon on Event produces favicon, touch, and PWA icon derivatives."""

    def test_uploading_square_icon_generates_all_derivatives(self, tmp_path: Path) -> None:
        """Saving an event with a 512x512 PNG writes every expected icon size in MEDIA_ROOT."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon_file = SimpleUploadedFile("icon.png", _make_png_bytes(), content_type="image/png")
            event = Event.objects.create(
                name="PyCon Upload",
                slug="pycon-upload",
                year=2027,
                icon=icon_file,
                is_active=True,
            )

            icons = event_media_icons(event.slug)
            assert set(icons) == {key for key, _filename in ALL_ICON_KEYS}
            assert event.has_generated_icons is True

            for _key, filename, expected_size in PNG_ICON_SPECS:
                rel = icon_storage_path(event.slug, filename)
                with default_storage.open(rel, "rb") as handle, Image.open(handle) as img:
                    assert img.size == (expected_size, expected_size)

            ico_rel = icon_storage_path(event.slug, "favicon.ico")
            with default_storage.open(ico_rel, "rb") as handle, Image.open(handle) as ico:
                assert ico.format == "ICO"

    def test_non_square_icon_is_padded_to_square(self, tmp_path: Path) -> None:
        """A rectangular source icon is centered on a transparent square canvas before resizing."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon_file = SimpleUploadedFile(
                "wide.png", _make_png_bytes(width=400, height=200), content_type="image/png"
            )
            event = Event.objects.create(
                name="Wide Logo Conf",
                slug="wide-conf",
                year=2027,
                icon=icon_file,
                is_active=True,
            )
            rel = icon_storage_path(event.slug, "icon-192.png")
            with default_storage.open(rel, "rb") as handle, Image.open(handle) as img:
                assert img.size == (192, 192)
                assert img.mode == "RGBA"

    def test_clearing_icon_removes_generated_derivatives(self, tmp_path: Path) -> None:
        """Clearing Event.icon cleans up the generated icon directory so fallback resumes."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon_file = SimpleUploadedFile("icon.png", _make_png_bytes(), content_type="image/png")
            event = Event.objects.create(
                name="Clearable",
                slug="clearable",
                year=2027,
                icon=icon_file,
                is_active=True,
            )
            assert event.has_generated_icons is True

            event.icon = ""
            event.save()
            refreshed = Event.objects.get(pk=event.pk)
            assert refreshed.has_generated_icons is False
            assert event_media_icons(refreshed.slug) == {}

    def test_replacing_icon_overwrites_derivatives_without_duplicates(self, tmp_path: Path) -> None:
        """Uploading a second icon replaces existing derived files cleanly."""
        with override_settings(MEDIA_ROOT=tmp_path):
            first = SimpleUploadedFile("a.png", _make_png_bytes(color="#ff0000"), "image/png")
            event = Event.objects.create(name="Replace", slug="replace", icon=first)

            second = SimpleUploadedFile("b.png", _make_png_bytes(color="#00ff00"), "image/png")
            event.icon = second
            event.save()

            rel = icon_storage_path(event.slug, "icon-192.png")
            with default_storage.open(rel, "rb") as handle, Image.open(handle) as img:
                pixel = img.getpixel((96, 96))
                assert isinstance(pixel, tuple)
                assert pixel[:3] == (0, 255, 0)

    def test_invalid_or_missing_source_returns_false(self, tmp_path: Path) -> None:
        """Corrupt or absent icon files return False instead of crashing."""
        with override_settings(MEDIA_ROOT=tmp_path):
            assert generate_event_icons("", "anything.png") is False
            assert generate_event_icons("missing", "does-not-exist.png") is False

            bad = default_storage.save(
                "event_branding/corrupt/icon.png",
                SimpleUploadedFile("bad.png", b"not-an-image"),
            )
            assert generate_event_icons("corrupt", bad) is False
            assert event_media_icons("") == {}
            remove_event_icons("")

    def test_theme_color_validator(self) -> None:
        """Only 6-digit hex codes are accepted for theme_color."""
        event = Event(name="Bad Color", slug="bad-color", theme_color="blue")
        with pytest.raises(ValidationError):
            event.full_clean()

        event.theme_color = "#1a2b3c"
        event.full_clean()

    def test_update_fields_without_icon_or_slug_skips_icon_work(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Partial saves for unrelated fields do not touch icon storage."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon_file = SimpleUploadedFile("icon.png", _make_png_bytes(), "image/png")
            event = Event.objects.create(name="Partial", slug="partial-save", icon=icon_file)

            called = False

            def _fail(*_args: object, **_kwargs: object) -> bool:
                nonlocal called
                called = True
                return False

            monkeypatch.setattr("events.models.generate_event_icons", _fail)
            monkeypatch.setattr("events.models.remove_event_icons", _fail)
            event.name = "Partial Renamed"
            event.save(update_fields=["name"])
            assert called is False

    def test_slug_rename_moves_generated_icons(self, tmp_path: Path) -> None:
        """Renaming an event slug cleans up the old icon prefix and generates under the new one."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon_file = SimpleUploadedFile("icon.png", _make_png_bytes(), "image/png")
            event = Event.objects.create(name="Slugged", slug="old-slug", icon=icon_file)
            assert event_media_icons("old-slug")

            event.slug = "new-slug"
            event.save()
            assert event_media_icons("old-slug") == {}
            assert event_media_icons("new-slug")

    def test_decompression_bomb_returns_false(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Image.DecompressionBombError during Pillow decode returns False cleanly."""
        with override_settings(MEDIA_ROOT=tmp_path):
            saved = default_storage.save(
                "event_branding/bomb/icon.png",
                SimpleUploadedFile("bomb.png", _make_png_bytes(), "image/png"),
            )

            def _bomb(*_args: object, **_kwargs: object) -> object:
                msg = "image exceeds limit"
                raise Image.DecompressionBombError(msg)

            monkeypatch.setattr(Image, "open", _bomb)
            assert generate_event_icons("bomb", saved) is False


@pytest.mark.django_db
class TestEventBrandingRendering:
    """Context processor, base template, and Talk.get_image_url reflect uploaded branding."""

    @override_settings(DEFAULT_EVENT="branded-conf")
    def test_uploaded_branding_renders_in_base_template(
        self, client: Client, tmp_path: Path
    ) -> None:
        """Uploaded logo, generated favicon files, and theme color appear on rendered pages."""
        with override_settings(MEDIA_ROOT=tmp_path):
            logo = SimpleUploadedFile(
                "brand.svg",
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>',
                content_type="image/svg+xml",
            )
            icon = SimpleUploadedFile("icon.png", _make_png_bytes(), content_type="image/png")
            Event.objects.create(
                name="Branded Conf",
                slug="branded-conf",
                year=2027,
                logo=logo,
                icon=icon,
                theme_color="#0f4c81",
                is_active=True,
                visibility=Event.Visibility.PUBLIC,
            )

            request = RequestFactory().get("/")
            ctx = branding(request)
            assert ctx["brand_theme_color"] == "#0f4c81"
            assert ctx["brand_logo_url"].endswith(".svg")
            assert "favicon_ico" in ctx["brand_media_icons"]

            response = client.get("/")
            html = response.content.decode()
            assert '<meta name="theme-color" content="#0f4c81"' in html
            assert ctx["brand_logo_url"] in html
            assert ctx["brand_media_icons"]["apple_touch_icon"] in html

    @override_settings(DEFAULT_EVENT="default-brand")
    def test_event_without_uploads_falls_back_cleanly(self) -> None:
        """Events without uploaded assets keep default theme color and empty logo/media icons."""
        Event.objects.create(
            name="Default Brand",
            slug="default-brand",
            year=2027,
            is_active=True,
        )
        ctx = branding(RequestFactory().get("/"))
        assert ctx["brand_theme_color"] == DEFAULT_THEME_COLOR
        assert ctx["brand_logo_url"] == ""
        assert ctx["brand_media_icons"] == {}

    def test_talk_get_image_url_uses_event_default_talk_image(self, tmp_path: Path) -> None:
        """Talk.get_image_url falls back to Event.default_talk_image before static default.jpg."""
        with override_settings(MEDIA_ROOT=tmp_path):
            default_img = SimpleUploadedFile(
                "fallback.png", _make_png_bytes(width=120, height=63), content_type="image/png"
            )
            event = Event.objects.create(
                name="Fallback Img Event",
                slug="fallback-img",
                default_talk_image=default_img,
                is_active=True,
            )
            talk = baker.make(Talk, event=event, image="", external_image_url="")
            assert talk.get_image_url() == event.default_talk_image.url


@pytest.mark.django_db
class TestSiteWebmanifest:
    """Dynamic /site.webmanifest serves per-event metadata and valid icon URLs."""

    @override_settings(DEFAULT_EVENT="pwa-conf")
    def test_manifest_uses_uploaded_media_icons(self, client: Client, tmp_path: Path) -> None:
        """An event with uploaded icon serves its generated 192/512 media icons in the manifest."""
        with override_settings(MEDIA_ROOT=tmp_path):
            icon = SimpleUploadedFile("icon.png", _make_png_bytes(), content_type="image/png")
            Event.objects.create(
                name="PWA Conf 2027",
                slug="pwa-conf",
                year=2027,
                icon=icon,
                theme_color="#225588",
                is_active=True,
            )
            response = client.get("/site.webmanifest")
            assert response.status_code == HTTPStatus.OK
            assert response["Content-Type"] == "application/manifest+json"
            data = response.json()
            assert data["name"] == "PWA Conf 2027 Talks"
            assert data["short_name"] == "PWA Conf 2027"
            assert data["theme_color"] == "#225588"
            assert data["display"] == "standalone"
            assert [icon_entry["sizes"] for icon_entry in data["icons"]] == ["192x192", "512x512"]
            assert all("event_branding/pwa-conf/icons/" in e["src"] for e in data["icons"])

    @override_settings(DEFAULT_EVENT="pyconde-pydata-2026")
    def test_manifest_falls_back_to_checked_in_static_icons(self, client: Client) -> None:
        """Legacy events using static/images/<slug>/ emit valid static icon URLs."""
        Event.objects.create(
            name="PyCon DE 2026",
            slug="pyconde-pydata-2026",
            year=2026,
            is_active=True,
        )
        response = client.get("/site.webmanifest")
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert [icon_entry["sizes"] for icon_entry in data["icons"]] == ["192x192", "512x512"]
        assert all("pyconde-pydata-2026/android-chrome-" in e["src"] for e in data["icons"])

    @override_settings(DEFAULT_EVENT="")
    def test_manifest_without_event_returns_safe_defaults(self, client: Client) -> None:
        """Even with no events configured, /site.webmanifest returns valid JSON with no icons."""
        response = client.get("/site.webmanifest")
        assert response.status_code == HTTPStatus.OK
        data = response.json()
        assert data["name"] == "Talks"
        assert data["short_name"] == "Talks"
        assert data["icons"] == []


@pytest.mark.django_db
class TestSocialCardTemplate:
    """Admin-uploaded SocialCardTemplate rows drive TalkImageGenerator before disk fallbacks."""

    def test_admin_exposes_social_card_template_inline_for_existing_event(self) -> None:
        """EventAdmin includes SocialCardTemplateInline once an event exists."""
        event = Event.objects.create(name="Inline Conf", slug="inline-conf")
        model_admin = EventAdmin(Event, AdminSite())
        request = RequestFactory().get("/")
        assert SocialCardTemplateInline in model_admin.get_inlines(request, event)
        assert model_admin.get_inlines(request, None) == []

    def test_select_template_prefers_active_db_template_and_custom_colors(
        self, tmp_path: Path
    ) -> None:
        """Active DB templates override disk templates and honor configured hex colors."""
        with override_settings(MEDIA_ROOT=tmp_path):
            event = Event.objects.create(name="Card Conf", slug="card-conf")
            inactive_img = SimpleUploadedFile(
                "inactive.png", _make_png_bytes(width=192, height=108, color="#000000"), "image/png"
            )
            SocialCardTemplate.objects.create(
                event=event,
                name="Inactive",
                image=inactive_img,
                is_active=False,
            )
            active_img = SimpleUploadedFile(
                "custom-bg.png",
                _make_png_bytes(width=192, height=108, color="#223344"),
                "image/png",
            )
            tpl = SocialCardTemplate.objects.create(
                event=event,
                name="Dark Variant",
                image=active_img,
                title_color="#ff1122",
                speaker_color="#33ee44",
                code_color="#5566ff",
                is_active=True,
            )
            assert str(tpl) == "card-conf: Dark Variant"

            talk = baker.make(Talk, event=event)
            img, colors = TalkImageGenerator()._select_template(talk)
            assert img.size == (192, 108)
            assert colors == {
                "title": (0xFF, 0x11, 0x22),
                "speaker": (0x33, 0xEE, 0x44),
                "code": (0x55, 0x66, 0xFF),
            }

            ctx = ImportContext(
                event_slug=event.slug,
                verbosity=VerbosityLevel.MINIMAL,
                log_fn=lambda *_args, **_kwargs: None,
                event_obj=event,
            )
            assert latest_template_mtime(ctx) == pytest.approx(tpl.updated_at.timestamp())

    def test_select_template_falls_back_to_media_directory_when_no_db_templates(
        self, tmp_path: Path
    ) -> None:
        """Events without DB templates still read PNGs from MEDIA_ROOT/social_card_templates/."""
        with override_settings(MEDIA_ROOT=tmp_path):
            event = Event.objects.create(name="Legacy Cards", slug="legacy-cards")
            tpl_dir = tmp_path / "social_card_templates" / event.slug
            tpl_dir.mkdir(parents=True)
            (tpl_dir / "social-card-blue.png").write_bytes(_make_png_bytes(width=160, height=90))

            talk = baker.make(Talk, event=event)
            img, colors = TalkImageGenerator()._select_template(talk)
            assert img.size == (160, 90)
            assert colors["code"] == (255, 255, 255)

            ctx = ImportContext(
                event_slug=event.slug,
                verbosity=VerbosityLevel.MINIMAL,
                log_fn=lambda *_args, **_kwargs: None,
                event_obj=event,
            )
            assert latest_template_mtime(ctx) is not None

    def test_parse_hex_rgb_handles_valid_and_invalid_values(self) -> None:
        """_parse_hex_rgb parses 6-digit hex strings and returns None on blank or bad input."""
        assert _parse_hex_rgb("#1a2b3c") == (0x1A, 0x2B, 0x3C)
        assert _parse_hex_rgb("") is None
        assert _parse_hex_rgb("#zzz000") is None
        assert _parse_hex_rgb("#123") is None


@pytest.mark.django_db
class TestServiceWorkerView:
    """Root-scoped /sw.js serves the offline schedule Service Worker with safe cache headers."""

    def test_service_worker_endpoint_serves_javascript_with_root_scope(
        self, client: Client
    ) -> None:
        """Anonymous requests receive /sw.js with no-cache and Service-Worker-Allowed: /."""
        resp = client.get("/sw.js")
        assert resp.status_code == HTTPStatus.OK
        assert resp["Content-Type"].startswith("application/javascript")
        assert resp["Cache-Control"] == "no-cache"
        assert resp["Service-Worker-Allowed"] == "/"
        body = resp.content.decode()
        assert "conference-portal-v2" in body
        assert "HX-Request" in body
        assert "isLogoutOrDelete" in body

    def test_authenticated_html_responses_receive_private_no_store(self, client: Client) -> None:
        """Authenticated HTML pages emit Cache-Control: private, no-store so SW never caches PII."""
        from users.models import CustomUser  # noqa: PLC0415

        Event.objects.create(
            name="SW Auth Conf",
            slug="sw-auth-conf",
            is_active=True,
            visibility=Event.Visibility.PUBLIC,
        )
        user = CustomUser.objects.create_user(email="sw-user@example.com")
        client.force_login(user)

        resp = client.get("/")
        assert resp.status_code == HTTPStatus.OK
        cache_control = resp["Cache-Control"].lower()
        assert "private" in cache_control
        assert "no-store" in cache_control


@pytest.mark.django_db(transaction=True)
def test_branding_cache_is_dropped_after_the_icons_exist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A save outside a transaction drops the branding cache again once the icon files exist.

    In autocommit the post_save signal drops the cache at once, before the icons are generated. A
    render in between would cache the event without icons until the TTL ran out.
    """
    seen: list[bool] = []

    def record() -> None:
        seen.append(bool(event_media_icons("cache-order")))

    monkeypatch.setattr("events.signals.invalidate_branding_cache", record)
    monkeypatch.setattr("events.models.invalidate_branding_cache", record)
    with override_settings(MEDIA_ROOT=tmp_path):
        Event.objects.create(
            name="Cache Order",
            slug="cache-order",
            icon=SimpleUploadedFile("icon.png", _make_png_bytes(), "image/png"),
        )

    assert seen == [False, True]


def test_a_thin_icon_gets_a_small_canvas() -> None:
    """The canvas is a square of the longest side, which for this image was 8000 pixels."""
    assert _square_rgba(Image.new("RGB", (8000, 10))).size == (512, 512)
