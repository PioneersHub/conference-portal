"""
Render a talk's Markdown description as sanitized HTML.

``talk.description`` comes from Pretalx, from whatever a speaker typed into a third-party form, and
this filter is the one place the site emits it as unescaped HTML. So the sanitizer pass below is
load-bearing: nh3 keeps only the tags, attributes and URL schemes listed here and drops the rest,
including every event handler and any ``javascript:`` URL.
"""

import hashlib

import markdown
import nh3
import structlog
from django import template
from django.conf import settings
from django.core.cache import cache
from django.utils.safestring import SafeString, mark_safe


logger = structlog.get_logger(__name__)

register = template.Library()

#: Raise the version whenever the allowed tags, attributes, schemes or extensions change. Otherwise
#: pages keep showing HTML that was sanitized by the old rules until the entry expires.
_CACHE_PREFIX = "markdown:v1"
_CACHE_SECONDS = 3600

#: Tags a description may use. Anything else is removed and its text kept, except a script or a
#: style element, which nh3 removes with its content.
ALLOWED_TAGS = frozenset(
    {
        "a",
        "abbr",
        "acronym",
        "b",
        "blockquote",
        "code",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "i",
        "li",
        "ol",
        "p",
        "pre",
        "strong",
        "ul",
    },
)

#: Attributes kept per tag. Every other attribute, a style or an onclick too, is removed.
ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "abbr": {"title"},
    "acronym": {"title"},
}

#: URL schemes a link may use. A relative URL is kept as well.
ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto"})

#: ``extra`` brings abbreviations, footnotes and fenced code. ``magiclink`` turns a bare URL into a
#: link, as speakers expect from Pretalx.
_MARKDOWN_EXTENSIONS = ["extra", "pymdownx.magiclink"]


def _markdown_parser() -> markdown.Markdown:
    """
    Return a parser for one description.

    A Markdown instance keeps state between documents (footnotes, abbreviations), so each call gets
    a new one. magiclink would also turn a bare email address into a mailto link; it stays plain
    text, as it was before, so a speaker's address is not made easier to harvest.
    """
    parser = markdown.Markdown(extensions=_MARKDOWN_EXTENSIONS)
    parser.inlinePatterns.deregister("magic-mail")
    return parser


def _to_html(text: str) -> str:
    """Convert the first ``MARKDOWN_MAX_CHARS`` characters of *text* to sanitized HTML."""
    limit = settings.MARKDOWN_MAX_CHARS
    if len(text) > limit:
        logger.warning("Markdown text is too long and was cut", length=len(text), limit=limit)
    return nh3.clean(
        _markdown_parser().convert(text[:limit]),
        tags=set(ALLOWED_TAGS),
        attributes={tag: set(names) for tag, names in ALLOWED_ATTRIBUTES.items()},
        url_schemes=set(ALLOWED_URL_SCHEMES),
    )


@register.filter
def render_markdown(text: str | None) -> SafeString:
    """
    Convert *text* from Markdown to HTML, keeping only the allowed tags and links.

    The parser's time grows with the square of the length: for every link that is opened and never
    closed it scans the rest of the text. So a text is cut at a limit, and its HTML is kept.
    """
    source = text or ""
    digest = hashlib.sha256(source.encode()).hexdigest()
    key = f"{_CACHE_PREFIX}:{settings.MARKDOWN_MAX_CHARS}:{digest}"
    try:
        html = str(cache.get_or_set(key, lambda: _to_html(source), timeout=_CACHE_SECONDS))
    except Exception as exc:  # noqa: BLE001  # driver-specific errors, see utils.ratelimit
        logger.warning("Markdown cache unreachable", error_type=type(exc).__name__)
        html = _to_html(source)
    return mark_safe(html)  # noqa: S308  # nosec: B308, B703  # nh3 sanitized it in _to_html
