"""Date, HTML-text, and publication-window helpers shared by source adapters."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape

# Feed text mixes markup with prose about code, where ``Vec<T>`` and
# ``a < b and c > d`` are content. A tag counts as markup when its name is one
# of these lowercase or uppercase elements, when it has a quoted attribute, or
# when the same text closes it. A capitalized name alone is a type
# (``Vec<Time>``), and a bare hyphenated name is a placeholder
# (``<your-api-key>``). ``object``, ``map``, ``data``, ``param``, ``option``,
# ``select``, and ``output`` are left out because they are common type names.
_HTML_ELEMENTS = frozenset((
    "a abbr acronym address article aside audio b bdi bdo big blockquote body br button "
    "caption center cite code col colgroup dd del details dfn div dl dt em embed "
    "figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header hr html i iframe "
    "img input ins kbd label legend li link main mark meta nav noscript ol p picture pre "
    "q s samp script section small source span strike strong style sub summary sup svg "
    "table tbody td tfoot th thead time title tr tt u ul var video wbr"
).split())
# Elements that a browser puts on their own line or in their own cell. Removing
# one leaves a break, so the texts on each side do not become one word.
_BREAKING_ELEMENTS = frozenset((
    "address article aside blockquote br button caption center dd details dialog div dl dt "
    "fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 head header hgroup hr "
    "legend li main menu nav ol optgroup option p pre search section summary table "
    "tbody td tfoot th thead title tr ul"
).split())
# Marks a break until the text is assembled. XML text cannot contain it, and one
# in a JSON source also becomes a space.
_BREAK = "\x00"
# The first attribute form lets a quoted value contain ``<`` or ``>``; its
# bound keeps an unclosed quote from costing a scan of the whole text.
_ATTRIBUTES = (
    r"(?:(?:[^<>\"']|\"[^\"]{0,2000}\"|'[^']{0,2000}')*|[^<>]*)"
)
_TAG = re.compile(
    rf"<(?P<name>[A-Za-z][\w:.-]*)(?P<attributes>(?=[\s/>]){_ATTRIBUTES})>"
    r"|</(?P<closed>[A-Za-z][^\s<>]*)[^<>]*>"
    r"|<[!?][^<>]+>"
)
_CLOSING_NAME = re.compile(r"</([A-Za-z][^\s<>]*)")
_QUOTED_ATTRIBUTE = re.compile(r"\s[^<>\"'=]*=\s*[\"']")
# Evidence that a whole fragment was escaped twice, not that prose names a tag.
_ESCAPED_FRAGMENT = re.compile(
    r"</[a-z][^<>]*>|<(?:br|hr|img|wbr)\b[^<>]*>"
    r"|\A\s*<(?:p|div|ul|ol|li|h[1-6]|table|blockquote|figure)\b[^<>]*>",
    re.IGNORECASE,
)
# An escaped media embed inside otherwise ordinary markup.
_ESCAPED_EMBED = re.compile(r"<(?:img|video|audio|iframe|source)\s[^<>]*\bsrc=[\"']", re.IGNORECASE)
_EMBED_TAG = re.compile(
    rf"</?(?P<name>figure|figcaption|picture|img|video|audio|iframe|source)\b{_ATTRIBUTES}>",
    re.IGNORECASE,
)


def parse_feed_date(text: str | None) -> datetime | None:
    """Parse RFC822 or ISO8601 dates; return aware UTC datetime or None."""
    if not text:
        return None
    text = text.strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, IndexError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _tag_replacement(name: str | None) -> str:
    return _BREAK if name is not None and name.lower() in _BREAKING_ELEMENTS else ""


def _remove_tags(text: str) -> tuple[str, bool]:
    """Remove markup from ``text`` and report whether there was any.

    Each breaking element leaves a ``_BREAK``.
    """
    closed = set(_CLOSING_NAME.findall(text))
    found = False

    def replacement(match: re.Match[str]) -> str:
        nonlocal found
        name = match.group("name")
        if name is not None and not (
            name in closed
            or name in _HTML_ELEMENTS
            or (name.isupper() and name.lower() in _HTML_ELEMENTS
                and not (len(name) == 1 and text[max(0, match.start() - 1):match.start()].isalnum()))
            or _QUOTED_ATTRIBUTE.search(match.group("attributes"))
        ):
            return match.group()
        found = True
        return _tag_replacement(name or match.group("closed"))

    return _TAG.sub(replacement, text), found


def strip_html(text: str | None) -> str:
    """Reduce feed HTML to plain text without deleting code-like prose.

    Tags are removed before entities are decoded, so an escaped ``&lt;`` stays
    text. Some feeds escape a complete fragment, or a media embed, a second
    time; those forms are recognized after decoding. A paragraph, list item,
    line break, or other breaking element leaves one space. The result is plain
    text and can contain ``<``. It is not safe to insert into HTML without escaping.
    """
    stripped, had_tags = _remove_tags(text or "")
    decoded = unescape(stripped)
    if not had_tags and _ESCAPED_FRAGMENT.search(decoded):
        decoded = unescape(_remove_tags(decoded)[0])
    elif _ESCAPED_EMBED.search(decoded):
        decoded = _EMBED_TAG.sub(lambda match: _tag_replacement(match.group("name")), decoded)
    return " ".join(part for piece in decoded.split(_BREAK) if (part := piece.strip()))


def publication_in_window(
    published: datetime, cutoff: datetime, window_end: datetime
) -> bool:
    """Whether a publication belongs to the fixed half-open corpus window."""
    return cutoff <= published < window_end
