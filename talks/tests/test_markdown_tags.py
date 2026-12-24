"""Tests for the filter that renders a talk's Markdown description."""

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from talks.templatetags import markdown_tags
from talks.templatetags.markdown_tags import render_markdown


if TYPE_CHECKING:
    from pytest_django import Settings


@pytest.mark.parametrize(
    ("markdown_source", "must_not_contain"),
    [
        ("<script>alert(1)</script>", "<script"),
        ("<script>alert(1)</script>", "alert"),
        ("<img src=x onerror=alert(1)>", "onerror"),
        ("<p onclick='alert(1)'>hi</p>", "onclick"),
        ("[click](javascript:alert(1))", "javascript:"),
        ('<a href="javascript:alert(1)">x</a>', "javascript:"),
        ("<iframe src='https://evil.example'></iframe>", "<iframe"),
        ("<span style='color:red'>x</span>", "style"),
    ],
)
def test_active_content_is_removed(markdown_source: str, must_not_contain: str) -> None:
    """
    Scripts, event handlers, styles and javascript: URLs never reach the page.

    ``talk.description`` comes from Pretalx, from whatever a speaker typed into a third-party form,
    and this filter is the one place the site emits it unescaped. Adding a tag or an attribute to
    the allowlist should fail here rather than in production.
    """
    rendered = str(render_markdown(markdown_source))
    assert must_not_contain not in rendered.lower()


def test_a_link_keeps_only_its_address_and_title() -> None:
    """A class could make a link look like a button of the portal, and an id could shadow ours."""
    source = '<a href="https://example.com" title="t" class="btn" id="login" target="x">x</a>'
    rendered = str(render_markdown(source))
    assert 'href="https://example.com"' in rendered
    assert 'title="t"' in rendered
    assert not any(name in rendered for name in ("class", "id=", "target"))


def test_an_ordinary_link_is_kept() -> None:
    """Sanitizing must not be so aggressive that a normal link in an abstract disappears."""
    rendered = str(render_markdown("[docs](https://example.com)"))
    assert 'href="https://example.com"' in rendered


def test_a_bare_url_becomes_a_link() -> None:
    """Speakers paste plain URLs and expect them to be clickable, as on Pretalx."""
    rendered = str(render_markdown("See https://example.com/a?b=1 for more."))
    assert '<a href="https://example.com/a?b=1"' in rendered


def test_a_url_in_code_stays_text() -> None:
    """Code is shown as written: a URL inside it is not turned into a link."""
    rendered = str(render_markdown("Run `curl https://example.com` now."))
    assert "<a" not in rendered


def test_a_bare_email_address_stays_text() -> None:
    """A speaker's address is not turned into a mailto link that is easier to harvest."""
    rendered = str(render_markdown("Write to someone@example.com."))
    assert "<a" not in rendered
    assert "someone@example.com" in rendered


def test_markdown_formatting_is_kept() -> None:
    """Headings, lists, emphasis and code blocks survive the sanitizer."""
    rendered = str(render_markdown("## Plan\n\n- **one**\n- *two*\n\n```\ncode\n```"))
    for tag in ("<h2>", "<ul>", "<li>", "<strong>", "<em>", "<pre>", "<code>"):
        assert tag in rendered


def test_footnotes_do_not_leak_into_the_next_description() -> None:
    """Each description gets its own parser, so one talk's footnotes never show on another."""
    render_markdown("Claim[^1].\n\n[^1]: Secret source.")
    rendered = str(render_markdown("No notes here."))
    assert "Secret source" not in rendered


def test_an_empty_description_renders_nothing() -> None:
    """A talk without a description gives an empty string, not the text "None"."""
    assert str(render_markdown(None)) == ""


def test_a_long_text_is_cut_and_parsed_once(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """The parser needs seconds for a long text full of open links, on every view of the page."""
    settings.MARKDOWN_MAX_CHARS = 100
    parser = SimpleNamespace(convert=Mock(return_value="<p>x</p>"))
    monkeypatch.setattr(markdown_tags, "_markdown_parser", lambda: parser)
    for _view in range(2):
        assert render_markdown("[a](" * 1000) == "<p>x</p>"
    parser.convert.assert_called_once_with(("[a](" * 1000)[:100])


def test_a_new_limit_applies_at_once(settings: Settings) -> None:
    """Otherwise the page would show the text cut at the old limit for up to an hour."""
    text = "one two three"
    settings.MARKDOWN_MAX_CHARS = 3
    assert render_markdown(text) == "<p>one</p>"
    settings.MARKDOWN_MAX_CHARS = 100
    assert render_markdown(text) == "<p>one two three</p>"


def test_an_unreachable_cache_does_not_break_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """The text is parsed again then, as it was before there was a cache."""
    broken = SimpleNamespace(get_or_set=Mock(side_effect=ConnectionError))
    monkeypatch.setattr(markdown_tags, "cache", broken)
    assert render_markdown("**bold**") == "<p><strong>bold</strong></p>"
