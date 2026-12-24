"""How a search term is matched: substring, whole word, and with or without case."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db.models import Q

from .models import MAX_TALK_TITLE_LENGTH


if TYPE_CHECKING:
    from django.http import HttpRequest


#: Longest search term. The database can run it as a regular expression over every talk, and the
#: page is public. A full title fits, because people paste one, and half of its last word would find
#: nothing in a whole-word search. The search fields have the same maximum length.
MAX_QUERY_LENGTH = MAX_TALK_TITLE_LENGTH


def whole_word_pattern(term: str) -> str:
    r"""
    Return a regex matching *term* only where a word starts and ends.

    Written with alternation rather than ``\b`` or a lookaround because the same pattern is handed
    to two engines: Python's ``re`` on SQLite and POSIX ARE on PostgreSQL. In ARE, ``\b`` is a
    backspace, not a boundary. Alternation and a negated ``\w`` class mean the same thing in both.

    The term is escaped, so nothing the visitor types becomes a quantifier or a group. That keeps
    the match linear in the length of the text: there is no backtracking to blow up.
    """
    return rf"(^|[^\w]){re.escape(term)}([^\w]|$)"


def search_term(request: HttpRequest) -> str:
    """Return the search term of the query string, cut to the length the database gets to see."""
    return (request.GET.get("q") or "").strip()[:MAX_QUERY_LENGTH]


@dataclass(frozen=True)
class SearchOptions:
    """
    A search term plus the two switches that decide how strictly it matches.

    Substring matching is the default and finds "ast" inside "fast", "Sebastian" and "astronomy".
    Whole word and case sensitivity are how a visitor asks for the acronym instead.
    """

    query: str = ""
    whole_word: bool = False
    case_sensitive: bool = False

    @classmethod
    def from_request(cls, request: HttpRequest) -> SearchOptions:
        """Read the query and both switches off the query string."""
        return cls(
            query=search_term(request),
            whole_word=request.GET.get("whole_word") == "1",
            case_sensitive=request.GET.get("case_sensitive") == "1",
        )

    def field_q(self, field: str) -> Q:
        """
        Return a Q matching *field* against the query under these options.

        Plain substring search stays on ``icontains`` so the common case keeps using the lookup the
        database optimizes for. Case-sensitive search goes through the regex lookup rather than
        ``contains``: SQLite's ``LIKE`` ignores case for ASCII, so ``contains`` there would quietly
        behave like ``icontains`` and the switch would do nothing in development.
        """
        if not (self.whole_word or self.case_sensitive):
            return Q(**{f"{field}__icontains": self.query})
        lookup = "regex" if self.case_sensitive else "iregex"
        pattern = whole_word_pattern(self.query) if self.whole_word else re.escape(self.query)
        return Q(**{f"{field}__{lookup}": pattern})

    def pattern(self) -> re.Pattern[str]:
        """
        Return a compiled regex for the query, matching the same text as ``field_q``.

        The whole query is one term, as it is in the database: "deep learning" finds that phrase,
        not each word on its own. Whole word uses a lookbehind and a lookahead here rather than the
        alternation of ``whole_word_pattern``. This pattern only runs in Python, and consuming the
        character next to the term would put it inside the highlighted span.
        """
        term = re.escape(self.query)
        if self.whole_word:
            term = rf"(?<!\w){term}(?!\w)"
        return re.compile(term, re.NOFLAG if self.case_sensitive else re.IGNORECASE)

    def matches(self, text: str) -> bool:
        """
        Return True if *text* matches the query, the in-memory counterpart of ``field_q``.

        The schedule holds its talks in a list by the time it filters them, so it cannot ask the
        database. Both paths have to agree or the same search would return different talks in the
        list and the schedule. The highlighter marks what ``pattern`` finds, so using it here as
        well keeps the marks on exactly the text that made a talk match.
        """
        return bool(text) and self.pattern().search(text) is not None
