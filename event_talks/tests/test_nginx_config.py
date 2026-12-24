"""
Check the nginx templates in ``deploy/nginx`` by reading them.

Nothing in CI starts nginx, and the servers get these files by hand, so a limit or a mask that is
lost in an edit would stay unnoticed.
"""

import re
from pathlib import Path

import pytest


NGINX = Path(__file__).resolve().parents[2] / "deploy" / "nginx"
SITE = (NGINX / "talks.example.com").read_text(encoding="utf-8")


def _block(start: str) -> str:
    """Return the text from ``start`` to the end of its block, at the same indentation."""
    indent = re.search(rf"^( *){re.escape(start)}", SITE, re.MULTILINE)
    assert indent is not None, start
    return SITE[indent.start() :].split(f"\n{indent[1]}}}", 1)[0]


def _limit_key(address: str) -> str:
    """Return the key nginx counts a request under, from the patterns in the template."""
    rules = re.findall(r'"~(\S+)" \$net_', SITE)
    assert rules
    matches = (re.match(rule.replace("(?<", "(?P<"), address) for rule in rules)
    return next((match[1] for match in matches if match), address)


def test_the_venue_has_limits_of_its_own() -> None:
    """All attendees at the venue share one address, and so would share one visitor's allowance."""
    zones = dict(re.findall(r"^limit_(?:req|conn)_zone (\S+) zone=(\w+):", SITE, re.MULTILINE))
    assert zones.keys() == {"$client_key", "$venue_key", "$limit_key"}
    pages = _block("location / {\n        # Only one")
    for limit in ("req zone=pages", "req zone=venue", "conn pages_conn", "conn venue_conn"):
        assert f"limit_{limit} " in pages


def test_files_do_not_use_up_the_allowance_for_pages() -> None:
    """A page load needs many assets, and nginx sends them from disk."""
    for location in ("location ^~ /static/ {", "location ^~ /media/ {"):
        assert "zone=files " in _block(location)
        assert "zone=pages" not in _block(location)


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("2001:db8:1:2::1", "2001:db8:1:2:a:b:c:d", True),
        ("2001:db8::1", "2001:db8::a:b:c:d", True),
        ("2001::7:a:b:c:d", "2001::7:1:2:3:4", True),
        ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ("192.0.2.1", "192.0.2.2", False),
    ],
)
def test_one_ipv6_network_counts_as_one_visitor(first: str, second: str, *, same: bool) -> None:
    """An IPv6 connection owns a /64 and could use a fresh address for each request."""
    assert (_limit_key(first) == _limit_key(second)) is same
