"""
The Content-Security-Policy, and the templates' side of keeping it strict.

The policy lets an inline script run only with the nonce of its response and allows no inline event
handler or eval() at all. The template scans below fail the moment someone adds an onclick= or a
script without the nonce, which the browser would otherwise block silently in production.
"""

import re
from http import HTTPStatus
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client, override_settings
from django.urls import reverse


TEMPLATES = sorted(Path(settings.BASE_DIR, "templates").rglob("*.html"))
#: An inline event handler attribute, such as onclick= or onchange=.
HANDLER_RE = re.compile(r"\son[a-z]+\s*=\s*[\"']", re.IGNORECASE)
#: A script tag without a src, that is, an inline script.
INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.IGNORECASE)


def _script_src(header: str) -> str:
    """Return the script-src directive of a CSP header."""
    return next(part for part in header.split(";") if part.strip().startswith("script-src"))


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda path: str(path.name))
def test_templates_have_no_inline_event_handlers(template: Path) -> None:
    """A nonce cannot cover an on* attribute, so the browser would block it."""
    assert not HANDLER_RE.search(template.read_text()), f"{template} has an on* handler"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda path: str(path.name))
def test_inline_scripts_carry_the_nonce(template: Path) -> None:
    """Every inline script names the nonce; any other one would be blocked."""
    for tag in INLINE_SCRIPT_RE.findall(template.read_text()):
        assert 'nonce="{{ csp_nonce }}"' in tag, f"{template}: {tag}"


@pytest.mark.django_db
def test_page_script_runs_with_the_header_nonce(client: Client) -> None:
    """The nonce in the header is the one the page's inline script carries."""
    response = client.get(reverse("home"))
    header = response.headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", header)

    assert nonce is not None
    assert f'nonce="{nonce.group(1)}"' in response.content.decode()


@pytest.mark.django_db
def test_script_src_allows_no_inline_code_or_eval(client: Client) -> None:
    """Without these two, an injected script tag or onerror= attribute does not run."""
    script_src = _script_src(client.get(reverse("home")).headers["Content-Security-Policy"])

    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_not_found_page_has_the_policy(client: Client) -> None:
    """The site's own 404 page is covered too, not only the views."""
    response = client.get("/this-page-does-not-exist/")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert "script-src" in response.headers["Content-Security-Policy"]


def test_talk_images_on_pretalx_may_load() -> None:
    """The importer links talk images on Pretalx, so the policy must allow that host."""
    img_src = settings.SECURE_CSP["img-src"]
    assert "pretalx.com" in img_src
    assert "*.pretalx.com" in img_src
    assert "*.gravatar.com" in img_src


def test_script_src_excludes_broad_video_domains() -> None:
    """Only exact player script hosts belong in script-src, not apex or video-media CDNs."""
    script_src = set(settings.SECURE_CSP["script-src"])
    assert "*.googlevideo.com" not in script_src
    assert "vimeo.com" not in script_src
    assert "youtube.com" not in script_src
    assert "player.vimeo.com" in script_src
    assert "www.youtube.com" in script_src


def test_server_error_template_needs_no_javascript() -> None:
    """500.html renders without a request or CSP nonce, so it must not load scripts."""
    html = Path(settings.BASE_DIR, "templates", "500.html").read_text()
    assert "<script" not in html.lower()


@pytest.mark.django_db
def test_forms_may_only_post_here_or_to_discord(client: Client) -> None:
    """Form-action has no fallback, so a missing directive allows every host."""
    header = client.get(reverse("home")).headers["Content-Security-Policy"]
    assert "form-action 'self' https://discord.com" in header


@pytest.mark.django_db
def test_script_src_is_exactly_this_list(client: Client) -> None:
    """Every script of a listed host may run, so a new host has to be a decision."""
    script_src = _script_src(client.get(reverse("home")).headers["Content-Security-Policy"])
    sources = {source for source in script_src.split()[1:] if not source.startswith("'nonce-")}
    assert sources == {
        "'self'",
        "player.vimeo.com",
        "f.vimeocdn.com",
        "www.youtube.com",
        "s.ytimg.com",
        "challenges.cloudflare.com",
    }
