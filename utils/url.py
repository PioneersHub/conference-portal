"""Utility functions for URL manipulation."""

import re
from typing import NamedTuple
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlsplit, urlunsplit


# YouTube video IDs are 11 characters of the URL-safe base64 alphabet.
YOUTUBE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Path prefixes that carry the video ID in the next segment. ``watch`` is missing on purpose:
# it carries the ID in the ``v`` query parameter instead.
YOUTUBE_ID_PATH_PREFIXES = ("embed", "shorts", "live", "v")

YOUTUBE_EMBED_URL = "https://www.youtube.com/embed/{video_id}"
# A youtube-nocookie.com embed stays on that host: an organizer who chose it chose not to set
# YouTube's tracking cookies until the visitor presses play.
YOUTUBE_NOCOOKIE_EMBED_URL = "https://www.youtube-nocookie.com/embed/{video_id}"

# Query parameters that must not be carried over into the embed URL: ``v`` and ``t`` are
# translated, the rest are link-sharing noise that means nothing to the embedded player.
YOUTUBE_DROPPED_PARAMS = frozenset({"v", "t", "feature", "si", "pp", "ab_channel"})

# Vimeo video IDs are numeric.
VIMEO_ID_PATTERN = re.compile(r"^\d+$")

VIMEO_EMBED_URL = "https://player.vimeo.com/video/{video_id}"

# Vimeo privacy hashes are short runs of letters and digits. Path segments arrive URL-decoded, so
# without this check a "hash" of ..%2F.. or %23 would walk up the path or start a fragment.
VIMEO_HASH_PATTERN = re.compile(r"^[A-Za-z0-9]+$")

# The domains each provider serves videos from. A host matches when it is one of these or a
# subdomain of one (www.youtube.com, m.youtube.com, player.vimeo.com).
YOUTUBE_DOMAINS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
VIMEO_DOMAINS = ("vimeo.com",)
VIDEO_DOMAINS = YOUTUBE_DOMAINS + VIMEO_DOMAINS

# A link with any other scheme is not a web page on that host, whatever its host part says.
# ``javascript://youtube.com/%0A;alert(1)`` parses with hostname "youtube.com".
WEB_SCHEMES = ("http", "https")

# A plain DNS hostname: dot-separated labels of letters, digits and hyphens. Every provider domain
# looks like this, so anything else is rejected before the suffix comparison rather than being
# compared as a string.
#
# The point is not tidiness. Python's urlsplit and a browser disagree about where a host ends, and
# every character this excludes is one of the places they disagree. The host urlsplit reports for
# each of these ends in ".youtube.com", so a bare suffix test would accept it:
#
#   https://evil.example\.youtube.com/  -> "evil.example\.youtube.com"  (a browser: evil.example)
#   https://evil%.youtube.com/          -> "evil%.youtube.com"          (a browser: evil.example)
#   https://[::1%.youtube.com]/         -> "::1%.youtube.com"           (an IPv6 zone id)
#
# Requiring a hostname to actually look like a hostname settles all three without having to model
# each disagreement.
DNS_HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")

# A YouTube ``t`` offset as a share link writes it: plain seconds ("90" or "90s"), or hours,
# minutes and seconds ("1h2m3s", "1m30s", "2m"). re.ASCII keeps \d to ASCII digits, so "²" is not a
# number.
YOUTUBE_OFFSET_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$", re.ASCII)


class _ParsedURL(NamedTuple):
    """The parts of a URL the converters read: host, decoded path segments, and query."""

    host: str
    segments: list[str]
    args: dict[str, str]


def _parse(url: str) -> _ParsedURL | None:
    """
    Split *url* into lowercase host, non-empty decoded path segments, and query arguments.

    Returns None for a URL that cannot be parsed (a bad port or an unclosed IPv6 bracket), so a
    malformed link reads as "not a video" instead of raising. A query key given twice keeps its
    first value. Segments are decoded, so the patterns that check them see what a server would.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        # urlsplit checks the port only when it is read: a bad one raises here, not later.
        _ = parts.port
    except ValueError:
        return None
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    return _ParsedURL(host, segments, _query_args(parts.query))


def _query_args(query: str) -> dict[str, str]:
    """Return the arguments of *query*, keeping the first value of a repeated key."""
    args: dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        args.setdefault(key, value)
    return args


def _with_query(url: str, args: dict[str, str]) -> str:
    """
    Return *url* with its query replaced by *args*.

    An empty *args* leaves no ``?``.
    """
    return urlunsplit(urlsplit(url)._replace(query=urlencode(args)))


def add_query_param(url: str, key: str, value: str) -> str:
    """Return *url* with ``key=value`` added to its query, after any parameters it already has."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    return urlunsplit(parts._replace(query=urlencode([*query, (key, value)])))


def youtube_offset_seconds(value: str) -> int | None:
    """Return the seconds a YouTube ``t`` offset stands for, or None when it is not one."""
    match = YOUTUBE_OFFSET_RE.fullmatch(value)
    if not value or match is None:
        return None
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def is_on_domain(url: str, domains: tuple[str, ...]) -> bool:
    """
    Return whether the host of *url* is one of *domains* or a subdomain of one.

    Compares the parsed hostname, never the whole URL. A substring test would take a page on
    evil.example with "youtube.com" in its path for a YouTube link, and so would a host that only
    ends in the same letters without a dot before them. Only http and https URLs count.
    """
    try:
        parsed = urlparse(url)
        # ``hostname`` drops the port and any userinfo, and is already lowercased.
        hostname = parsed.hostname or ""
    except ValueError:
        return False
    if parsed.scheme.lower() not in WEB_SCHEMES:
        return False
    # A browser reads a backslash as a slash, so it can open another host than the one reported
    # here. A video link needs neither a backslash nor a user name.
    if "\\" in url or "@" in parsed.netloc:
        return False
    if not DNS_HOSTNAME_RE.fullmatch(hostname):
        return False
    return any(hostname == domain or hostname.endswith(f".{domain}") for domain in domains)


def is_youtube_url(url: str) -> bool:
    """Return whether *url* points at a YouTube host."""
    return is_on_domain(url, YOUTUBE_DOMAINS)


def is_vimeo_url(url: str) -> bool:
    """Return whether *url* points at a Vimeo host."""
    return is_on_domain(url, VIMEO_DOMAINS)


def youtube_video_id(url: str) -> str:
    """
    Return the video ID *url* points at, or "" when it is not a YouTube video URL.

    Every shape a YouTube link reaches us in is accepted: the short ``youtu.be/<id>`` form, the
    ``watch?v=<id>`` form a human copies from the address bar, and the ``embed`` / ``shorts`` /
    ``live`` / ``v`` paths. The mobile site (``m.youtube.com``) and ``youtube-nocookie.com`` embeds
    count too. The ID has to look like an ID, so an unrelated youtube.com URL (a channel page, say)
    reads as "no video" instead of yielding a nonsense ID.
    """
    parsed = _parse(url) if url else None
    if parsed is None:
        return ""

    match _youtube_host(parsed.host), parsed.segments:
        case "youtu.be", [short_id, *_]:
            candidate = short_id
        case "youtube-nocookie.com", ["embed", path_id, *_]:
            candidate = path_id
        case "youtube.com", [prefix, path_id, *_] if prefix in YOUTUBE_ID_PATH_PREFIXES:
            candidate = path_id
        case "youtube.com", _:
            candidate = parsed.args.get("v", "")
        case _:
            return ""

    return candidate if YOUTUBE_ID_PATTERN.match(candidate) else ""


def _youtube_host(host: str) -> str:
    """Return *host* without the ``www.`` or mobile ``m.`` prefix."""
    for prefix in ("www.", "m."):
        host = host.removeprefix(prefix)
    return host


def youtube_embed_url(url: str) -> str:
    """
    Return the framable form of a YouTube *url*, or *url* unchanged when it is not one.

    YouTube serves ``youtu.be`` and ``watch`` URLs with ``X-Frame-Options: SAMEORIGIN``, so a page
    that drops one into an iframe shows an empty box. Only ``/embed/<id>`` may be framed, and the
    IFrame API the player controls are built on needs it too. Links are stored in whatever form they
    arrive in (organizers paste short links, and old rows already hold them), so the conversion
    happens on the way out to the template rather than on the way in.

    Query parameters are carried over. A ``t`` offset from a shared link (``90``, ``90s`` or
    ``1m30s``) becomes the ``start`` parameter, in seconds, that the embedded player understands.

    ``enablejsapi=1`` is always set. The talk page attaches ``YT.Player`` to this iframe, and the
    player only talks to the page when the iframe was loaded with it. Without it ``onReady`` never
    fires and "Jump to" does nothing. ``Talk.save()`` adds it to the talk's own link, but a live
    stream's link comes from ``Streaming.video_link`` and never passes through there.
    """
    video_id = youtube_video_id(url)
    original = _parse(url) if video_id else None
    if original is None:
        return url

    nocookie = _youtube_host(original.host) == "youtube-nocookie.com"
    template = YOUTUBE_NOCOOKIE_EMBED_URL if nocookie else YOUTUBE_EMBED_URL
    args = {key: value for key, value in original.args.items() if key not in YOUTUBE_DROPPED_PARAMS}
    start = youtube_offset_seconds(original.args.get("t", ""))
    if start is not None:
        args["start"] = str(start)
    args["enablejsapi"] = "1"

    return _with_query(template.format(video_id=video_id), args)


def vimeo_embed_url(url: str) -> str:
    """
    Return the framable form of a Vimeo *url*, or *url* unchanged when it is not one.

    Vimeo has the same problem as YouTube: a ``vimeo.com/<id>`` watch page is served with ``X-Frame-
    Options: SAMEORIGIN`` and cannot be framed, only ``player.vimeo.com/video/<id>`` can. The Vimeo
    importer already stores the player URL, so this is for the links a human pastes, which is the
    form Vimeo's own share button hands out.

    Unlisted videos carry a privacy hash, either as a second path segment
    (``vimeo.com/<id>/<hash>``) or as ``?h=<hash>``. Both end up as the ``h`` parameter the player
    needs, without which an unlisted video refuses to load.

    Only the two shapes we actually receive are converted. Channel, showcase, and live-event URLs
    bury a number in the path that is not a video ID, so they are left alone rather than rewritten
    into a player URL that would point at nothing; ``vimeo_event_embed_url`` handles live events.
    """
    parsed = _parse(url) if url else None
    if parsed is None:
        return url

    match parsed.host.removeprefix("www."), parsed.segments:
        case "vimeo.com", [video_id]:
            privacy_hash = ""
        case "vimeo.com", [video_id, unlisted_hash]:
            privacy_hash = unlisted_hash
        case _:
            return url

    if not VIMEO_ID_PATTERN.match(video_id):
        return url

    args = dict(parsed.args)
    if privacy_hash:
        args["h"] = privacy_hash
    return _with_query(VIMEO_EMBED_URL.format(video_id=video_id), args)


def vimeo_event_embed_url(url: str) -> str:
    """
    Return the framable form of a Vimeo live-event *url*, or *url* unchanged when it is not one.

    The event page (``vimeo.com/event/<id>``, or ``vimeo.com/event/<id>/<hash>`` when unlisted) is
    what Vimeo's share button hands out, and it is served with ``X-Frame-Options: SAMEORIGIN``, so
    the player stayed blank. The embed form puts ``embed`` after the event ID and keeps the hash
    after it. A URL already in embed form is left as it is.
    """
    parsed = _parse(url) if url else None
    if parsed is None:
        return url

    match parsed.host.removeprefix("www."), parsed.segments:
        case "vimeo.com", ["event", event_id]:
            tail = ["embed"]
        case "vimeo.com", ["event", event_id, privacy_hash] if privacy_hash != "embed":
            tail = ["embed", privacy_hash]
        case _:
            return url

    if not VIMEO_ID_PATTERN.match(event_id) or not all(map(VIMEO_HASH_PATTERN.match, tail)):
        return url

    path = "/".join(["", "event", event_id, *tail])
    return _with_query(f"https://vimeo.com{path}", parsed.args)


def embeddable_video_url(url: str) -> str:
    """
    Return the form of *url* that may be loaded in an iframe, or *url* when nothing applies.

    The single entry point for the template-facing link: neither YouTube nor Vimeo lets its watch
    pages be framed, and both are stored in whatever shape they arrived in.
    """
    for convert in (youtube_embed_url, vimeo_embed_url, vimeo_event_embed_url):
        converted = convert(url)
        if converted != url:
            return converted
    return url
