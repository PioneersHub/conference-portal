"""
Django's ``makemessages`` with this project's defaults.

Every catalog used to record the line of each string (``#: talks/views.py:123``). Any edit above a
string moved those numbers, so each run rewrote thousands of lines in all three catalogs and buried
the real translation changes in the diff. The file name alone still tells a translator where to
look. The ignore list was a flag everyone had to remember; it is the default now.
"""

from typing import Any

from django.core.management.commands import makemessages


#: Trees that hold no source strings of the app: dependencies, build output, uploads, and docs.
DEFAULT_IGNORE_PATTERNS = (
    ".venv/*",
    "staticfiles/*",
    "media/*",
    "docs/*",
    "site/*",
    ".claude/*",
    "node_modules/*",
)


# Django's makemessages.Command is itself a BaseCommand, which the analyzer cannot see.
class Command(makemessages.Command):  # NOSONAR
    """Extract strings with file-only locations and the project's ignore list."""

    def handle(self, *args: Any, **options: Any) -> None:
        """Fill in the project defaults for options the caller did not set."""
        if options.get("add_location") is None:
            options["add_location"] = "file"
        options["ignore_patterns"] = [*options.get("ignore_patterns", []), *DEFAULT_IGNORE_PATTERNS]
        super().handle(*args, **options)
