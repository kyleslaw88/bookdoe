"""Clean a provider description before it is stored.

Open Library editors append other-language descriptions to a work's description, after a ``----------``
rule and a ``###<Language>-language description:`` heading. Only the part before the first such rule is
the work's own description.
"""
from __future__ import annotations

import re

_FOREIGN_SECTION = re.compile(r"(?:^|\n)[ \t]*-{3,}[ \t]*\r?\n+[ \t]*#*[ \t]*[^\n]{1,40}?-language description:?", re.IGNORECASE)


def strip_foreign_sections(text: str | None) -> str | None:
    """Cut at the first rule followed by a ``...-language description:`` heading; unchanged when none or when nothing precedes it."""
    if not text:
        return text
    m = _FOREIGN_SECTION.search(text)
    if not m:
        return text
    kept = text[: m.start()].strip()
    return kept or text
