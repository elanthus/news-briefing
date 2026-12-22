"""Date, HTML-text, and publication-window helpers shared by source adapters."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape

# Feed text mixes markup with prose about code, where ``Vec<T>`` and
# ``a < b and c > d`` are content. Only these forms count as markup: a known
# element, a hyphenated custom element, any tag with a quoted attribute, any
# closing tag, and a declaration or processing instruction. ``object``,
# ``map``, ``data``, ``param``, ``option``, ``select``, and ``output`` are left
# out because they are common type names (``List<Object>``) and rare in feeds.
_HTML_ELEMENTS = (
    "a abbr acronym address article aside audio b bdi bdo big blockquote body br button "
    "caption center cite code col colgroup dd del details dfn div dl dt em embed "
    "figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header hr html i iframe "
    "img input ins kbd label legend li link main mark meta nav noscript ol p picture pre "
    "q s samp script section small source span strike strong style sub summary sup svg "
    "table tbody td tfoot th thead time title tr tt u ul var video wbr"
)
_LOWER_NAMES = _HTML_ELEMENTS.replace(" ", "|")
# Feeds write names in one case. A capitalized name is a type (``Vec<Time>``),
# and so is a single uppercase letter attached to a word (``Box<B>``).
_UPPER_NAMES = "|".join(name.upper() for name in _HTML_ELEMENTS.split() if len(name) > 1)
_UPPER_LETTERS = "".join(name.upper() for name in _HTML_ELEMENTS.split() if len(name) == 1)
_HTML_TAG = re.compile(
    r"<(?:"
    rf"(?:{_LOWER_NAMES}|{_UPPER_NAMES}|(?<!\w<)[{_UPPER_LETTERS}]|[A-Za-z][A-Za-z0-9]*-[\w.-]*)"
    r"(?=[\s/>])[^<>]*"
    r"|[A-Za-z][\w:.-]*\s[^<>\"'=]*=\s*[\"'][^<>]*"
    r"|/[A-Za-z][^<>]*"
    r"|[!?][^<>]+"
    r")>"
)
# Evidence that a whole fragment was escaped twice, not that prose names a tag.
_ESCAPED_MARKUP = re.compile(r"</[a-z][^<>]*>|<(?:br|img)\b[^<>]*>", re.IGNORECASE)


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


def strip_html(text: str | None) -> str:
    """Reduce feed HTML to text without deleting code-like prose.

    Tags are removed before entities are decoded, so an escaped ``&lt;`` stays
    text. Some feeds escape the complete fragment a second time. That case is
    recognized when the source had no tags but decoding reveals them.
    """
    source = text or ""
    stripped, tags = _HTML_TAG.subn("", source)
    decoded = unescape(stripped)
    if not tags and _ESCAPED_MARKUP.search(decoded):
        decoded = unescape(_HTML_TAG.sub("", decoded))
    return decoded.strip()


def publication_in_window(
    published: datetime, cutoff: datetime, window_end: datetime
) -> bool:
    """Whether a publication belongs to the fixed half-open corpus window."""
    return cutoff <= published < window_end
