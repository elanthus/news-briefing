#!/usr/bin/env python3
"""Offline unit and failure-mode tests for fetch_news.py.

Everything under test here is deterministic and offline. Network boundaries
are patched only where the behavior at that boundary is itself the contract.

Run:
    python3 -m unittest -v
"""

import http.server
import io
import json
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import corpus_schema
import fetch_news
from corpus_schema import canonicalize_url
from fetch_news import DEFAULT_SOURCES_PATH, DEFAULT_WINDOW_HOURS, positive_int
from news_fetch import (
    collect,
    curation,
    destinations,
    model,
    transport,
)
from news_fetch.config import load_sources
from news_fetch.curation import apply_global_context_budget, dedupe, prepare_category, sort_items
from news_fetch.feed_xml import parse_feed_xml
from news_fetch.relevance import is_relevant_item
from news_fetch.sources import common, hn, reddit, rss
from news_fetch.sources.common import parse_feed_date, publication_in_window, strip_html
from news_fetch.sources.hn import fetch_hn
from news_fetch.sources.reddit import _reddit_md_text, fetch_reddit
from news_fetch.transport import MAX_RESPONSE_BYTES


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


class ParseFeedDateTest(unittest.TestCase):
    """Feeds disagree on date format; every accepted form must normalize to UTC."""

    def test_parses_supported_formats_to_utc(self):
        cases = [
            # RFC 822 / RFC 2822 — what RSS 2.0 pubDate uses
            ("Sat, 08 Aug 2026 14:30:00 GMT", utc(2026, 8, 8, 14, 30)),
            ("Sat, 08 Aug 2026 14:30:00 -0400", utc(2026, 8, 8, 18, 30)),
            # ISO 8601 — what Atom published/updated uses
            ("2026-08-08T14:30:00Z", utc(2026, 8, 8, 14, 30)),
            ("2026-08-08T14:30:00+00:00", utc(2026, 8, 8, 14, 30)),
            ("2026-08-08T10:30:00-04:00", utc(2026, 8, 8, 14, 30)),
            # surrounding whitespace is common and must not break parsing
            ("  2026-08-08T14:30:00Z  ", utc(2026, 8, 8, 14, 30)),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(parse_feed_date(text), expected)

    def test_naive_timestamps_are_assumed_utc(self):
        """A feed that omits the offset must not silently shift by local time."""
        for text in ("Sat, 08 Aug 2026 14:30:00", "2026-08-08T14:30:00"):
            with self.subTest(text=text):
                parsed = parse_feed_date(text)
                self.assertEqual(parsed, utc(2026, 8, 8, 14, 30))
                self.assertIsNotNone(parsed.tzinfo)

    def test_returns_none_for_unusable_input(self):
        for text in (None, "", "   ", "not a date"):
            with self.subTest(text=text):
                self.assertIsNone(parse_feed_date(text))

    def test_malformed_rfc_dates_cannot_escape_parser_exceptions(self):
        for error in (OverflowError, IndexError):
            with (self.subTest(error=error.__name__),
                  patch.object(common, "parsedate_to_datetime", side_effect=error)):
                self.assertIsNone(parse_feed_date("malformed"))

    def test_result_is_always_timezone_aware(self):
        """Cutoff comparison is `published < cutoff`; a naive value would raise."""
        parsed = parse_feed_date("2026-08-08T14:30:00")
        self.assertLess(parsed, datetime.now(timezone.utc))


class PublicationWindowTest(unittest.TestCase):
    def test_window_includes_start_and_excludes_end(self):
        cutoff = utc(2026, 8, 8, 12)
        window_end = utc(2026, 8, 9, 12)

        self.assertTrue(publication_in_window(cutoff, cutoff, window_end))
        self.assertFalse(publication_in_window(window_end, cutoff, window_end))
        self.assertFalse(
            publication_in_window(utc(2026, 8, 8, 11, 59, 59), cutoff, window_end)
        )
        self.assertFalse(
            publication_in_window(utc(2026, 8, 9, 12, 0, 1), cutoff, window_end)
        )


class StripHtmlTest(unittest.TestCase):
    def test_removes_tags_and_unescapes_entities(self):
        self.assertEqual(strip_html("<p>A &amp; B</p>"), "A & B")

    def test_trims_surrounding_whitespace(self):
        self.assertEqual(strip_html("  <b>x</b> "), "x")

    def test_handles_missing_text(self):
        """findtext() returns None for absent elements; that must not raise."""
        self.assertEqual(strip_html(None), "")

    def test_keeps_code_like_angle_brackets(self):
        cases = {
            "Why Vec&lt;T&gt; and Result&lt;T, E&gt; matter": "Why Vec<T> and Result<T, E> matter",
            "Why Vec<T> matters": "Why Vec<T> matters",
            "if a &lt; b and c &gt; d": "if a < b and c > d",
            "if a < b and c > d": "if a < b and c > d",
            "List<Object> in Java": "List<Object> in Java",
            "Vec<Time> and Box<B>": "Vec<Time> and Box<B>",
            "The &lt;datasette-lite&gt; Web Component": "The <datasette-lite> Web Component",
            "git clone <repo-name>": "git clone <repo-name>",
            "<p>Use the &lt;b&gt;bold&lt;/b&gt; tag</p>": "Use the <b>bold</b> tag",
            "How the &lt;details&gt; element works": "How the <details> element works",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(strip_html(source), expected)

    def test_removes_every_markup_form(self):
        cases = {
            '<a href="https://ex.com">x</a><br/>y': "x y",
            '<g-emoji class="g">z</g-emoji>': "z",
            '<path d="M0 0"/>w</svg>': "w",
            "<!-- note --><?php x ?>v": "v",
            "<P>One <B>two</B><BR>": "One two",
            '<img src="https://x/i.png" alt="p < 0.05">Results': "Results",
            '<a href="https://x/a" title="Vec<T> explained">post</a>': "post",
            '<img alt="a > b">c': "c",
            "<ruby>x</ruby><math><mi>y</mi></math><o:p>z</o:p>": "xyz",
            "<Div>w</Div> word<B>bold</B>": "w wordbold",
            "<g-emoji>v</g-emoji>": "v",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(strip_html(source), expected)

    def test_breaking_elements_separate_the_text_around_them(self):
        cases = {
            "<p>One.</p><p>Two.</p>": "One. Two.",
            "<p>One.</p>\n\n<P>Two.</P>": "One. Two.",
            "Hello<br>World<BR/>again": "Hello World again",
            "<ul><li>2024</li><li>15% growth</li></ul>": "2024 15% growth",
            "<h1>Title</h1>Body": "Title Body",
            "<tr><td>4</td><td>5</td></tr>": "4 5",
            "<select><option>Red</option><option>Blue</option></select>": "Red Blue",
            "<button>Yes</button><button>No</button>": "Yes No",
            "Option<T> and Option<U>": "Option<T> and Option<U>",
            "AI\0model": "AI model",
            "&lt;p&gt;One.&lt;/p&gt;&lt;p&gt;Two.&lt;/p&gt;": "One. Two.",
            '<p>A</p>B&lt;figure&gt;&lt;img src="https://x/i.png"&gt;&lt;/figure&gt;C': "A B C",
            "un<em>believ</em>able <b>H</b><sub>2</sub>O": "unbelievable H2O",
            "Two  spaces\nand a line": "Two  spaces\nand a line",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(strip_html(source), expected)

    def test_removes_markup_that_a_feed_escaped_twice(self):
        self.assertEqual(strip_html("&lt;p&gt;A &amp;amp; B&lt;/p&gt;"), "A & B")
        self.assertEqual(strip_html("one&lt;br /&gt;two"), "one two")
        self.assertEqual(strip_html("one&lt;hr /&gt;two"), "one two")
        self.assertEqual(strip_html("&lt;p&gt;Opening tag only"), "Opening tag only")

    def test_removes_an_escaped_media_embed_beside_real_markup(self):
        self.assertEqual(
            strip_html('<p>Before</p>&lt;figure&gt;&lt;img src="https://x/i.png" alt="d"&gt;&lt;/figure&gt;'),
            "Before",
        )

    def test_unclosed_tags_do_not_backtrack(self):
        for hostile in ("<" * 200_000, "<p " * 100_000, "<x y=\"" + "=\"" * 100_000,
                        "<a b='" * 50_000, "&lt;img " * 50_000, "</a" * 100_000):
            started = time.perf_counter()
            strip_html(hostile)
            self.assertLess(time.perf_counter() - started, 5)


class FeedSummaryFallbackTest(unittest.TestCase):
    def test_item_published_during_fetch_is_outside_fixed_snapshot(self):
        feed = (b'<rss><channel>'
                b'<item><title>At boundary</title><link>https://ex.com/at</link>'
                b'<pubDate>Sat, 08 Aug 2026 12:00:00 GMT</pubDate></item>'
                b'<item><title>After boundary</title><link>https://ex.com/after</link>'
                b'<pubDate>Sat, 08 Aug 2026 12:00:01 GMT</pubDate></item>'
                b'</channel></rss>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed",
                utc(2026, 8, 7, 12), utc(2026, 8, 8, 12),
            )

        self.assertEqual(result.items, [])

    def test_rss_uses_content_encoded_when_description_is_empty(self):
        feed = (b'<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">'
                b'<channel><item><title>Story</title><link>https://ex.com/story</link>'
                b'<pubDate>Sat, 08 Aug 2026 12:00:00 GMT</pubDate>'
                b'<description> </description>'
                b'<content:encoded><![CDATA[<p>Full <b>technical</b> summary</p>]]>'
                b'</content:encoded></item></channel></rss>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["summary"], "Full technical summary")

    def test_atom_uses_content_when_summary_is_empty(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<title>Story</title><link href="https://ex.com/story"/>'
                b'<published>2026-08-08T12:00:00Z</published><summary />'
                b'<content type="html">&lt;p&gt;Detailed Atom content&lt;/p&gt;</content>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["summary"], "Detailed Atom content")

    def test_atom_prefers_alternate_link_over_self_link(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<title>Story</title>'
                b'<link rel="self" href="https://ex.com/feed-entry"/>'
                b'<link rel="alternate" href="https://ex.com/article"/>'
                b'<published>2026-08-08T12:00:00Z</published>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["url"], "https://ex.com/article")

    def test_atom_treats_omitted_rel_as_alternate(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<title>Story</title>'
                b'<link rel="self" href="https://ex.com/feed-entry"/>'
                b'<link href="https://ex.com/article"/>'
                b'<published>2026-08-08T12:00:00Z</published>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["url"], "https://ex.com/article")

    def test_atom_falls_back_when_no_alternate_link_exists(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<title>Story</title>'
                b'<link rel="self" href="https://ex.com/feed-entry"/>'
                b'<published>2026-08-08T12:00:00Z</published>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["url"], "https://ex.com/feed-entry")

    def test_atom_rejects_blank_links_and_strips_the_selected_href(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                b'<title>Story</title>'
                b'<link rel="alternate" href="   "/>'
                b'<link rel="alternate" href=" https://ex.com/article "/>'
                b'<published>2026-08-08T12:00:00Z</published>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(result.items[0]["url"], "https://ex.com/article")


class DevCommunityFeedFixturesTest(unittest.TestCase):
    """Recorded fixtures proving each dev_community primary-source feed added
    for issue #173 parses with the existing RSS/Atom subset.

    Each fixture is trimmed to two or three entries from the live feed
    (fetched with curl on 2026-09-06), keeping only the elements
    ``fetch_rss`` reads and dropping everything else (no DOCTYPE, dated
    entries), following the inline-fixture convention already used above.
    """

    def test_claude_code_releases_feed_parses(self):
        feed = (b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b'<entry><title>v2.1.263</title>'
                b'<link rel="alternate" type="text/html" '
                b'href="https://github.com/anthropics/claude-code/releases/tag/v2.1.263"/>'
                b'<updated>2026-09-06T02:54:20Z</updated>'
                b'<content type="html">Bug fixes and reliability improvements</content>'
                b'</entry>'
                b'<entry><title>v2.1.262</title>'
                b'<link rel="alternate" type="text/html" '
                b'href="https://github.com/anthropics/claude-code/releases/tag/v2.1.262"/>'
                b'<updated>2026-09-04T19:12:03Z</updated>'
                b'<content type="html">Adds background task support</content>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Claude Code Releases",
                "https://github.com/anthropics/claude-code/releases.atom",
                utc(2026, 9, 1), utc(2026, 9, 7),
            )
        self.assertEqual([item["title"] for item in result.items], ["v2.1.263", "v2.1.262"])
        self.assertEqual(
            result.items[0]["url"],
            "https://github.com/anthropics/claude-code/releases/tag/v2.1.263")
        self.assertTrue(all(item["source"] == "Claude Code Releases" for item in result.items))

    def test_codex_releases_feed_parses(self):
        feed = (b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b'<entry><title>rust-v0.154.0-alpha.4</title>'
                b'<link rel="alternate" type="text/html" '
                b'href="https://github.com/openai/codex/releases/tag/rust-v0.154.0-alpha.4"/>'
                b'<updated>2026-09-05T00:59:27Z</updated>'
                b'<content type="html">Release 0.154.0-alpha.4</content>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Codex Releases", "https://github.com/openai/codex/releases.atom",
                utc(2026, 9, 1), utc(2026, 9, 7),
            )
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0]["title"], "rust-v0.154.0-alpha.4")
        self.assertEqual(result.items[0]["source"], "Codex Releases")

    def test_mcp_servers_releases_feed_parses(self):
        feed = (b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b'<entry><title>Release 2026.8.31</title>'
                b'<link rel="alternate" type="text/html" '
                b'href="https://github.com/modelcontextprotocol/servers/releases/tag/2026.8.31"/>'
                b'<updated>2026-08-31T20:34:32Z</updated>'
                b'<content type="html">Updated packages: server-filesystem, server-memory</content>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "MCP Servers Releases",
                "https://github.com/modelcontextprotocol/servers/releases.atom",
                utc(2026, 8, 25), utc(2026, 9, 1),
            )
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0]["title"], "Release 2026.8.31")
        self.assertEqual(result.items[0]["source"], "MCP Servers Releases")

    def test_cursor_changelog_feed_parses(self):
        feed = (b'<?xml version="1.0" encoding="UTF-8"?>'
                b'<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">'
                b'<channel><title>Cursor Changelog</title>'
                b'<item><title>Self-hosted machines</title>'
                b'<link>https://cursor.com/changelog/self-hosted-machines</link>'
                b'<pubDate>Wed, 02 Sep 2026 00:00:00 GMT</pubDate>'
                b'<description>Cursor supports self-hosted machines, which let you keep tool '
                b'execution entirely in your own network.</description>'
                b'</item>'
                b'<item><title>Faster indexing</title>'
                b'<link>https://cursor.com/changelog/faster-indexing</link>'
                b'<pubDate>Mon, 31 Aug 2026 00:00:00 GMT</pubDate>'
                b'<description>Codebase indexing is now significantly faster.</description>'
                b'</item></channel></rss>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Cursor Changelog", "https://cursor.com/changelog/rss.xml",
                utc(2026, 8, 30), utc(2026, 9, 3),
            )
        self.assertEqual(
            [item["title"] for item in result.items],
            ["Self-hosted machines", "Faster indexing"])
        self.assertTrue(all(item["source"] == "Cursor Changelog" for item in result.items))

    def test_simon_willison_weblog_feed_parses(self):
        feed = (b'<?xml version="1.0" encoding="utf-8"?>'
                b'<feed xml:lang="en-us" xmlns="http://www.w3.org/2005/Atom">'
                b'<entry>'
                b'<title>Notes on an MCP server for Claude Code</title>'
                b'<link href="https://simonwillison.net/2026/Sep/6/mcp-notes/" rel="alternate"/>'
                b'<published>2026-09-06T14:40:07+00:00</published>'
                b'<updated>2026-09-06T14:40:07+00:00</updated>'
                b'<summary type="html">A look at wiring an MCP server into an agent.</summary>'
                b'</entry>'
                b'<entry>'
                b'<title>The purpose of DNS is to spread scams</title>'
                b'<link href="https://simonwillison.net/2026/Sep/6/dns-scams/" rel="alternate"/>'
                b'<published>2026-09-05T09:12:00+00:00</published>'
                b'<updated>2026-09-05T09:12:00+00:00</updated>'
                b'<summary type="html">A look at how spammers abuse domain registration.</summary>'
                b'</entry></feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = rss.fetch_rss(
                "Simon Willison's Weblog", "https://simonwillison.net/atom/everything/",
                utc(2026, 9, 1), utc(2026, 9, 7),
            )
        self.assertEqual(len(result.items), 2)
        self.assertTrue(is_relevant_item(result.items[0]))
        self.assertFalse(is_relevant_item(result.items[1]))


class RedditMdTextTest(unittest.TestCase):
    def test_extracts_post_body(self):
        content = '<table><tr><td><div class="md">hello <b>world</b></div></td></tr></table>'
        self.assertEqual(_reddit_md_text(content), "hello world")

    def test_returns_empty_when_no_body_present(self):
        self.assertEqual(_reddit_md_text("<div>link post, no selftext</div>"), "")


class DedupeTest(unittest.TestCase):
    """The same story arrives from several feeds; collapse it without losing items."""

    def test_drops_repeated_urls(self):
        items = [
            {"url": "https://example.com/a", "title": "First"},
            {"url": "https://example.com/a", "title": "Same story, other feed"},
        ]
        self.assertEqual(len(dedupe(items)), 1)

    def test_drops_typography_equivalent_titles(self):
        """Case and whitespace changes across syndicators do not add a story."""
        items = [
            {"url": "https://npr.org/x", "title": "Senate Confirms New Attorney General"},
            {"url": "https://thehill.com/y", "title": "senate  confirms new attorney general"},
        ]
        self.assertEqual(len(dedupe(items)), 1)

    def test_preserves_complete_titles_and_meaningful_punctuation(self):
        for first, second in (
            ("A common headline prefix " * 4 + "launch", "A common headline prefix " * 4 + "recall"),
            ("New C++ development tools", "New C# development tools"),
            ("Is this a release?", "Is this a release!"),
        ):
            with self.subTest(first=first):
                items = [{"url": "https://example.com/a", "title": first},
                         {"url": "https://example.com/b", "title": second}]
                self.assertEqual(dedupe(items), items)

    def test_complete_title_identity_precedes_field_truncation(self):
        prefix = "A long shared title " * 40
        items = [
            {"title": prefix + suffix, "url": f"https://example.com/{suffix}",
             "source": "Feed", "published": "2026-08-08T12:00:00+00:00"}
            for suffix in ("launch", "recall")
        ]
        kept, stats = prepare_category(items)
        self.assertEqual(len(kept), 2)
        self.assertEqual(stats["duplicates_dropped"], 0)
        self.assertEqual(stats["title_truncated"], 2)

    def test_normalizes_quote_dash_and_unicode_typography(self):
        items = [
            {"url": "https://example.com/a", "title": 'Café — “New tools”…'},
            {"url": "https://example.com/b", "title": 'CAFE\u0301 - "New tools"...'},
        ]
        self.assertEqual(dedupe(items), items[:1])

    def test_canonical_url_duplicates_still_keep_the_newest(self):
        items = [
            {"url": "https://example.com/a?utm_source=feed", "title": "Older title",
             "source": "Feed", "published": "2026-08-08T01:00:00+00:00"},
            {"url": "https://example.com/a", "title": "Newer title",
             "source": "Feed", "published": "2026-08-08T02:00:00+00:00"},
        ]
        kept, stats = prepare_category(items)
        self.assertEqual(kept, items[1:])
        self.assertEqual(stats["duplicates_dropped"], 1)
        self.assertEqual(stats["fetched"], 2)

    def test_keeps_first_occurrence(self):
        items = [
            {"url": "https://example.com/a", "title": "Original"},
            {"url": "https://example.com/a", "title": "Duplicate"},
        ]
        self.assertEqual(dedupe(items)[0]["title"], "Original")

    def test_keeps_distinct_items(self):
        items = [
            {"url": "https://example.com/a", "title": "Story A"},
            {"url": "https://example.com/b", "title": "Story B"},
        ]
        self.assertEqual(len(dedupe(items)), 2)

    def test_empty_url_is_not_treated_as_a_duplicate_key(self):
        """A missing url means link extraction failed, not that items match."""
        items = [
            {"url": "", "title": "Story A"},
            {"url": "", "title": "Completely unrelated story B"},
        ]
        self.assertEqual(len(dedupe(items)), 2)

    def test_empty_title_is_not_treated_as_a_duplicate_key(self):
        items = [
            {"url": "https://example.com/a", "title": ""},
            {"url": "https://example.com/b", "title": ""},
        ]
        self.assertEqual(len(dedupe(items)), 2)

    def test_tracking_parameters_do_not_defeat_url_deduplication(self):
        items = [
            {"title": "First title", "url": "https://Example.com/story?utm_source=rss&id=7#top"},
            {"title": "Different title", "url": "https://example.com/story?id=7"},
        ]
        self.assertEqual(dedupe(items), [items[0]])


class CanonicalizeUrlTest(unittest.TestCase):
    def test_removes_tracking_and_fragment_but_preserves_meaningful_query(self):
        url = "HTTPS://Example.COM/story/?b=2&utm_medium=rss&a=1&fbclid=x#comments"
        self.assertEqual(canonicalize_url(url), "https://example.com/story?a=1&b=2")

    def test_link_spelling_escapes_name_the_same_path(self):
        for stored, spelled in (
            ("https://ex.com/wiki/Warner_Bros.", "https://ex.com/wiki/Warner_Bros%2E"),
            ("https://ex.com/it's-here", "https://ex.com/it%27s-here"),
            ("https://ex.com/a)", "https://ex.com/a%29"),
            ("https://ex.com/a b", "https://ex.com/a%20b"),
            ("https://ex.com/q?x=1;", "https://ex.com/q?x=1%3b"),
        ):
            with self.subTest(stored=stored):
                self.assertEqual(canonicalize_url(stored), canonicalize_url(spelled))
                self.assertEqual(canonicalize_url(canonicalize_url(stored)), canonicalize_url(stored))
        self.assertNotEqual(
            canonicalize_url("https://ex.com/a%2Fb"), canonicalize_url("https://ex.com/a/b"))
        self.assertNotEqual(
            canonicalize_url("https://ex.com/a%252E"), canonicalize_url("https://ex.com/a."))

    def test_leaves_non_http_values_unchanged(self):
        self.assertEqual(canonicalize_url("mailto:news@example.com"),
                         "mailto:news@example.com")

    def test_preserves_article_identifying_and_unknown_query_parameters(self):
        url = "https://example.com/story?output=1&id=2&edition=west&utm_source=rss"
        self.assertEqual(
            canonicalize_url(url),
            "https://example.com/story?edition=west&id=2&output=1",
        )


class RelevanceTest(unittest.TestCase):
    def test_filters_obvious_noise_from_broad_ai_feed(self):
        item = {"source": "Wired", "title": "Hotels.com coupon codes", "summary": "Save today"}
        self.assertFalse(is_relevant_item(item))

    def test_keeps_ai_story_from_broad_feed(self):
        item = {"source": "Wired", "title": "A new chatbot", "summary": "An AI model launch"}
        self.assertTrue(is_relevant_item(item))

    def test_category_specific_feed_does_not_need_keywords(self):
        item = {"source": "TechCrunch AI", "title": "Data centers and the grid", "summary": ""}
        self.assertTrue(is_relevant_item(item))

    def test_github_changelog_keeps_only_ai_tool_updates(self):
        self.assertTrue(is_relevant_item({
            "source": "GitHub Changelog", "title": "Copilot code review improves", "summary": ""}))
        self.assertFalse(is_relevant_item({
            "source": "GitHub Changelog", "title": "Repository sidebar redesign", "summary": ""}))

    def test_simon_willison_weblog_keeps_only_ai_and_dev_tool_posts(self):
        self.assertTrue(is_relevant_item({
            "source": "Simon Willison's Weblog",
            "title": "Notes on running an MCP server for Claude Code",
            "summary": ""}))
        self.assertFalse(is_relevant_item({
            "source": "Simon Willison's Weblog",
            "title": "The purpose of DNS is to spread scams",
            "summary": ""}))

    def test_codex_releases_drops_prerelease_tags_and_keeps_stable_releases(self):
        for title in ("0.164.0-alpha.12", "rust-v0.163.0-alpha.11.2", "0.165.0-beta.1",
                      "0.165.0-rc1"):
            self.assertFalse(is_relevant_item({
                "source": "Codex Releases", "title": title, "summary": ""}), title)
        self.assertTrue(is_relevant_item({
            "source": "Codex Releases", "title": "0.164.0", "summary": "Stable release"}))
        self.assertTrue(is_relevant_item({
            "source": "Codex Releases", "title": "rust-v0.163.0", "summary": ""}))

    def test_prerelease_noise_applies_only_to_listed_sources(self):
        self.assertTrue(is_relevant_item({
            "source": "Claude Code Releases", "title": "v2.1.0-beta.1", "summary": ""}))

    def test_hacker_news_query_match_must_still_be_topically_relevant(self):
        self.assertFalse(is_relevant_item({
            "source": "Hacker News", "title": "Dithered QR Codes", "summary": ""}))
        self.assertTrue(is_relevant_item({
            "source": "Hacker News", "title": "Code was never the hard part", "summary": ""}))

    def test_keeps_ai_stories_that_never_say_ai(self):
        """Infrastructure and autonomy are AI industry news without the word."""
        for title in (
            "An Amazon data center could have the worst polluting power plant",
            "The first self-driving vehicle on Mars has proven a smashing success",
            "Nvidia's next GPU pushes inference costs down",
            "Chipmakers race to expand semiconductor capacity",
        ):
            with self.subTest(title=title):
                self.assertTrue(is_relevant_item(
                    {"source": "The Verge", "title": title, "summary": ""}))

    def test_model_names_with_an_attached_version_are_relevant(self):
        for source in ("The Verge", "Hacker News"):
            for title in (
                "GPT-4o mini now available in the API",
                "GPT4o gets a voice mode",
                "Llama4 tops the chart",
                "Qwen3 released",
                "Qwen3VL and Llama4Scout compared",
                "Running gpt-oss-120b at home",
                "GPT\u20114o pricing changes",
            ):
                with self.subTest(source=source, title=title):
                    self.assertTrue(is_relevant_item(
                        {"source": source, "title": title, "summary": ""}))

    def test_plural_terms_are_as_relevant_as_singular_ones(self):
        for source, titles in {
            "Ars Technica": ("LLMs cannot reason, study finds", "Why language models hallucinate",
                             "Chatbots are changing school", "Can AIs be conscious?", "Custom GPTs arrive"),
            "Hacker News": ("LLMs are eating search", "Agents that write tests", "Small models win",
                            "What developers want", "Prompts as programs", "Too many MCPs", "AIs play Diplomacy"),
            "GitHub Changelog": ("New models in public preview", "Custom agents for teams", "Private MCPs"),
            "Simon Willison's Weblog": ("Running LLMs on a laptop", "Reusable prompts"),
        }.items():
            for title in titles:
                with self.subTest(source=source, title=title):
                    self.assertTrue(is_relevant_item(
                        {"source": source, "title": title, "summary": ""}))

    def test_commerce_content_is_dropped_even_when_it_mentions_ai(self):
        """AI relevance terms must not override the commerce exclusion."""
        for title in (
            "Best GPU Deals (2026): Nvidia, AMD, and More",
            "The AI-powered HP OmniBook Is $550 Off Its Retail Price Today",
            "Surfshark Promo Codes: 87% Off AI Tools | August 2026",
            "Neural Earbuds Review (2026): Fun but Limited",
        ):
            with self.subTest(title=title):
                self.assertFalse(is_relevant_item(
                    {"source": "Wired", "title": title, "summary": ""}))

    def test_industry_moves_are_not_mistaken_for_commerce(self):
        """"Deal" is the standard word for an acquisition or contract."""
        for title in (
            "OpenAI signs multibillion-dollar cloud deal with Oracle",
            "Anthropic strikes chip deal with Google",
        ):
            with self.subTest(title=title):
                self.assertTrue(is_relevant_item(
                    {"source": "The Verge", "title": title, "summary": ""}))


class ReferenceBriefingCoverageTest(unittest.TestCase):
    """The filter must not delete stories the reference briefing led with.

    Every item cited in the committed briefing is a positive relevance fixture,
    including infrastructure and autonomous-vehicle stories that do not use
    the literal term "AI".
    """

    def test_no_cited_item_would_be_filtered_out(self):
        corpus = json.loads(Path("fixtures/corpus-2026-08-09.json").read_text(encoding="utf-8"))
        briefing = Path("fixtures/briefing-2026-08-09.md").read_text(encoding="utf-8")
        cited = set(re.findall(r"🔗\s*(?:HN:\s*)?(\S+)", briefing))
        dropped = [item["title"]
                   for items in corpus["categories"].values() for item in items
                   if item.get("url") in cited and not is_relevant_item(item)]
        self.assertEqual(dropped, [], f"filter removes cited stories: {dropped}")


class PrepareCategoryTest(unittest.TestCase):
    @staticmethod
    def item(n, source="A"):
        return {
            "title": f"Story {source} {n}",
            "url": f"https://example.com/{source}/{n}",
            "published": f"2026-08-08T{n:02d}:00:00+00:00",
            "source": source,
        }

    def test_caps_each_source_and_the_whole_category(self):
        items = [self.item(n, "A") for n in range(1, 6)]
        items += [self.item(n, "B") for n in range(1, 6)]
        kept, stats = prepare_category(items, source_cap=2, category_cap=3)
        self.assertEqual(len(kept), 3)
        self.assertLessEqual(sum(i["source"] == "A" for i in kept), 2)
        self.assertLessEqual(sum(i["source"] == "B" for i in kept), 2)
        self.assertEqual(stats["fetched"], 10)
        self.assertEqual(stats["kept"], 3)
        self.assertGreater(stats["source_cap_dropped"] + stats["category_cap_dropped"], 0)

    def test_reddit_sources_take_the_smaller_of_source_cap_and_reddit_cap(self):
        """Reddit's lower cap must not affect other sources, and a stricter cap wins."""
        reddit_cap = curation.REDDIT_SOURCE_CAP
        items = [self.item(n, "r/ClaudeAI") for n in range(1, reddit_cap + 4)]
        items += [self.item(n, "VendorFeed") for n in range(1, reddit_cap + 4)]
        for source_cap, expected_reddit in ((25, reddit_cap), (2, 2)):
            with self.subTest(source_cap=source_cap):
                kept, _stats = prepare_category(items, source_cap=source_cap, category_cap=60)
                self.assertEqual(sum(i["source"] == "r/ClaudeAI" for i in kept), expected_reddit)
                self.assertEqual(sum(i["source"] == "VendorFeed" for i in kept),
                                 min(source_cap, reddit_cap + 3))

    def test_reports_relevance_and_duplicate_drops(self):
        items = [
            {**self.item(1, "Wired"), "title": "AI model release"},
            {**self.item(2, "Wired"), "title": "Coupon codes"},
            {**self.item(3, "Wired"), "title": "Another AI story",
             "url": self.item(1, "Wired")["url"]},
        ]
        kept, stats = prepare_category(items)
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["relevance_dropped"], 1)
        self.assertEqual(stats["duplicates_dropped"], 1)

    def test_duplicate_keeps_newest_occurrence_not_source_completion_order(self):
        older = self.item(1, "A")
        newer = {**self.item(2, "B"), "url": older["url"]}
        kept, _stats = prepare_category([older, newer])
        self.assertEqual(kept, [newer])

    def test_truncates_bounded_text_and_reports_telemetry(self):
        item = {
            **self.item(1),
            "title": "é" * 400,
            "summary": "x" * 500,
        }
        kept, stats = prepare_category([item])
        self.assertLessEqual(len(kept[0]["title"].encode("utf-8")), corpus_schema.ITEM_TITLE_MAX_BYTES)
        self.assertEqual(len(kept[0]["summary"]), corpus_schema.ITEM_SUMMARY_MAX_CHARS)
        self.assertEqual(stats["title_truncated"], 1)
        self.assertEqual(stats["summary_truncated"], 1)

    def test_summary_budget_preserves_complete_feed_date_near_old_boundary(self):
        summary = (
            "The Trump administration is ending summertime smog restrictions on gasoline "
            "early this year in a bid to offer relief for high prices at the pump.  The "
            "Environmental Protection Agency (EPA) issued a waiver on Thursday allowing "
            "for sales of gasoline with a higher evaporation potential starting on Sept. 1, "
            "rather than the middle of the month."
        )
        kept, stats = prepare_category([{**self.item(1), "summary": summary}])

        self.assertEqual(kept[0]["summary"], summary)
        self.assertIn("starting on Sept. 1", kept[0]["summary"])
        self.assertEqual(stats["summary_truncated"], 0)

    def test_per_field_token_ceilings_are_derived_telemetry(self):
        limits = (
            (corpus_schema.ITEM_TITLE_MAX_BYTES, corpus_schema.ITEM_TITLE_MAX_TOKENS),
            (corpus_schema.ITEM_URL_MAX_BYTES, corpus_schema.ITEM_URL_MAX_TOKENS),
            (corpus_schema.ITEM_SUMMARY_MAX_BYTES, corpus_schema.ITEM_SUMMARY_MAX_TOKENS),
            (corpus_schema.ITEM_SOURCE_MAX_BYTES, corpus_schema.ITEM_SOURCE_MAX_TOKENS),
            (corpus_schema.ITEM_QUERY_MAX_BYTES, corpus_schema.ITEM_QUERY_MAX_TOKENS),
        )
        for byte_limit, reported_tokens in limits:
            with self.subTest(byte_limit=byte_limit):
                self.assertEqual(
                    corpus_schema.estimated_tokens_for_bytes(byte_limit),
                    reported_tokens)

    def test_drops_overlong_urls_instead_of_changing_their_identity(self):
        item = {**self.item(1), "url": "https://example.com/" + "x" * 3000}
        kept, stats = prepare_category([item])
        self.assertEqual(kept, [])
        self.assertEqual(stats["field_budget_dropped"], 1)

    def test_enforces_per_source_byte_budget(self):
        items = [
            {**self.item(n), "summary": "x" * 200}
            for n in range(1, 4)
        ]
        one_size, _ = curation.item_context_usage(items[0])
        kept, stats = prepare_category(
            items, source_byte_budget=one_size + 10)
        self.assertEqual(len(kept), 1)
        self.assertEqual(stats["source_budget_dropped"], 2)

    def test_enforces_one_global_budget_across_categories(self):
        first, first_stats = prepare_category([self.item(1, "A")])
        second, second_stats = prepare_category([self.item(2, "B")])
        size, tokens = curation.item_context_usage(first[0])
        categories = {"first": first, "second": second}
        processing = {"first": first_stats, "second": second_stats}
        used = apply_global_context_budget(
            categories, processing, byte_budget=size + (-size % 4))
        self.assertEqual(used, (size, tokens))
        self.assertEqual(len(categories["first"]), 1)
        self.assertEqual(categories["second"], [])
        self.assertEqual(processing["second"]["global_budget_dropped"], 1)

    def test_byte_ledger_preserves_v7_decimal_source_and_global_ceilings(self):
        items = [{**self.item(n), "summary": "x" * (390 + n % 4),
                  "url": f"https://example.com/{n}/" + "x" * 1500,
                  "published": "2026-08-08T12:00:00+00:00"}
                 for n in range(1, 100)]
        expected = []
        byte_total = token_total = 0
        for item in items:
            size, tokens = curation.item_context_usage(item)
            if (byte_total + size <= corpus_schema.SOURCE_CONTEXT_MAX_BYTES
                    and token_total + tokens <= corpus_schema.SOURCE_CONTEXT_MAX_TOKENS):
                expected.append(item)
                byte_total += size
                token_total += tokens
        kept, stats = prepare_category(items, source_cap=100, category_cap=100)
        self.assertEqual(kept, expected)
        self.assertEqual((stats["context_bytes"], stats["estimated_tokens"]),
                         (byte_total, token_total))
        categories = {f"category_{n}": [dict(item) for item in kept] for n in range(8)}
        processing = {name: dict(stats) for name in categories}
        expected_urls = []
        byte_total = token_total = 0
        for category in categories.values():
            for item in category:
                size, tokens = curation.item_context_usage(item)
                if (byte_total + size <= corpus_schema.GLOBAL_CONTEXT_MAX_BYTES
                        and token_total + tokens <= corpus_schema.GLOBAL_CONTEXT_MAX_TOKENS):
                    expected_urls.append(item["url"])
                    byte_total += size
                    token_total += tokens
        used = apply_global_context_budget(categories, processing)
        self.assertEqual([item["url"] for category in categories.values() for item in category],
                         expected_urls)
        self.assertEqual(used, (byte_total, token_total))

    def test_budget_totals_serialize_each_item_once_per_budget_pass(self):
        items = [self.item(n) for n in range(1, 4)]
        real_usage = curation.item_context_usage
        with patch.object(curation, "item_context_usage", wraps=real_usage) as usage:
            kept, stats = prepare_category(items)
        self.assertEqual(usage.call_count, len(items))

        categories = {"news": kept}
        processing = {"news": stats}
        with patch.object(curation, "item_context_usage", wraps=real_usage) as usage:
            apply_global_context_budget(categories, processing)
        self.assertEqual(usage.call_count, len(kept))


class HackerNewsTest(unittest.TestCase):
    def test_excludes_hits_after_the_fixed_snapshot(self):
        payload = {"hits": [
            {
                "objectID": "20", "title": "At boundary", "url": None,
                "story_text": "", "created_at_i": int(utc(2026, 8, 9).timestamp()),
                "points": hn.HN_MIN_POINTS, "num_comments": 1,
            },
            {
                "objectID": "21", "title": "After boundary", "url": None,
                "story_text": "", "created_at_i": int(utc(2026, 8, 9, 0, 0, 1).timestamp()),
                "points": hn.HN_MIN_POINTS, "num_comments": 1,
            },
        ]}
        with patch.object(
            transport, "http_get", return_value=json.dumps(payload).encode()
        ) as get:
            result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))

        self.assertEqual(result.items, [])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(get.call_args.args[0]).query)
        self.assertEqual(
            query["numericFilters"],
            [
                f"created_at_i>={int(utc(2026, 8, 8).timestamp())},"
                f"created_at_i<{int(utc(2026, 8, 9).timestamp())}"
            ],
        )

    def test_malformed_engagement_degrades_only_that_query(self):
        def hit(object_id, points, comments):
            return {
                "objectID": object_id, "title": f"Agent tools story {object_id}",
                "url": f"https://example.com/{object_id}", "story_text": "",
                "created_at_i": int(utc(2026, 8, 8, 12).timestamp()),
                "points": points, "num_comments": comments,
            }

        for bad in (25.5, "25", True, -1):
            with self.subTest(points=bad):
                payload = json.dumps({"hits": [hit("1", bad, 1)]}).encode()
                with patch.object(transport, "http_get", return_value=payload):
                    result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
                self.assertEqual(result.malformed_entries, 1)
                self.assertEqual(result.dated_entries, 1)
        payload = json.dumps({"hits": [hit("1", 30, 2.5)]}).encode()
        with patch.object(transport, "http_get", return_value=payload):
            result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(result.malformed_entries, 1)

        responses = {
            "agent tools": {"hits": [hit("10", 30, 4)]},
            "agent models": {"hits": [hit("11", 25.5, 4)]},
        }

        def fake_get(url, *args, **kwargs):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
            return json.dumps(responses[query]).encode()

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {},
                "hn_category": "news",
                "hn_queries": ["agent tools", "agent models"],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            argv = [
                "fetch_news.py",
                "--sources", str(sources),
                "--window-end", "2026-08-09T00:00:00+00:00",
                "-o", str(output),
            ]
            with (
                patch.object(fetch_news.sys, "argv", argv),
                patch.object(transport, "http_get", side_effect=fake_get),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = fetch_news.main()

            self.assertEqual(result, 0)
            corpus = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(corpus_schema.validate_corpus(corpus), [])
        self.assertEqual(
            [item["title"] for item in corpus["categories"]["news"]],
            ["Agent tools story 10"],
        )
        self.assertEqual(
            [(error["source_type"], error["source_id"]) for error in corpus["errors"]],
            [("hacker_news", "agent models")],
        )

    def test_minimum_point_threshold_is_inclusive(self):
        payload = {"hits": [{
            "objectID": "20", "title": "At the threshold", "url": None,
            "story_text": "", "created_at_i": 1786204800,
            "points": hn.HN_MIN_POINTS, "num_comments": 1,
        }]}
        with patch.object(transport, "http_get", return_value=json.dumps(payload).encode()):
            result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(len(result.items), 1)

    def test_null_engagement_is_zero_for_filtering_and_corpus_validation(self) -> None:
        payload = {"hits": [{
            "objectID": "20", "title": "Null engagement", "url": None,
            "story_text": "", "created_at_i": int(utc(2026, 8, 8, 12).timestamp()),
            "points": None, "num_comments": None,
        }]}
        encoded = json.dumps(payload).encode()
        with patch.object(transport, "http_get", return_value=encoded):
            filtered = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(filtered.items, [])

        with (
            patch.object(hn, "HN_MIN_POINTS", 0),
            patch.object(transport, "http_get", return_value=encoded),
        ):
            emitted = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(emitted.items[0]["points"], 0)
        self.assertEqual(emitted.items[0]["comments"], 0)
        from tests.test_corpus_schema import corpus as current_corpus
        from tests.test_corpus_schema import stats

        corpus = {
            "schema_version": 1,
            "generated_at": utc(2026, 8, 9).isoformat(),
            "cutoff": utc(2026, 8, 8).isoformat(),
            "window_hours": 24,
            "limits": {"source_cap": 25, "category_cap": 60},
            "categories": {"hn": emitted.items},
            "processing": {"hn": {
                "fetched": 1,
                "undated_dropped": 0,
                "relevance_dropped": 0,
                "duplicates_dropped": 0,
                "source_cap_dropped": 0,
                "category_cap_dropped": 0,
                "kept": 1,
            }},
            "errors": [],
        }
        corpus = current_corpus(
            categories=corpus["categories"],
            processing={"hn": stats()},
            generated_at=corpus["generated_at"], cutoff=corpus["cutoff"],
        )
        self.assertEqual(corpus_schema.validate_corpus(corpus), [])

    def test_carries_story_text_as_grounding_context(self):
        payload = {"hits": [{
            "objectID": "42", "title": "Ask HN", "url": None,
            "story_text": "<p>Measured details</p>", "created_at_i": 1786204800,
            "points": 21, "num_comments": 4,
        }]}
        with patch.object(transport, "http_get", return_value=json.dumps(payload).encode()):
            result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(result.items[0]["summary"], "Measured details")

    def test_points_floor_drop_is_counted_as_filtered(self):
        """A hit below the points floor is retrieval, not silence (issue #172).

        Without this count, a narrow query that found stories none of which
        reached the floor is indistinguishable from one that found nothing in
        the window at all, and both would be reported identically.
        """
        payload = {"hits": [{
            "objectID": "1", "title": "Below the floor", "url": None,
            "story_text": "", "created_at_i": int(utc(2026, 8, 8, 12).timestamp()),
            "points": hn.HN_MIN_POINTS - 1, "num_comments": 1,
        }]}
        with patch.object(transport, "http_get", return_value=json.dumps(payload).encode()):
            result = fetch_hn("prompt", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(result.items, [])
        self.assertEqual(result.dated_entries, 1)
        self.assertEqual(result.filtered_entries, 1)

    def test_isolates_malformed_hits_and_reports_partial_source_health(self):
        valid = {"objectID": "1", "title": "AI coding agent release",
                 "url": "https://example.com/agent", "story_text": "",
                 "created_at_i": int(utc(2026, 8, 8, 12).timestamp()),
                 "points": 30, "num_comments": 2}
        for bad, expected_dated, expected_parsed in (
            ({**valid, "created_at_i": "not a timestamp"}, 1, 2),
            ({**valid, "created_at_i": True}, 1, 2),
            ({**valid, "created_at_i": 1e100}, 1, 2),
            ({**valid, "points": "30"}, 2, 2),
            ({**valid, "num_comments": -1}, 2, 2),
            ({**valid, "story_text": []}, 2, 2),
            ("not an object", 1, 1),
        ):
            with self.subTest(bad=bad):
                payload = json.dumps({"hits": [valid, bad]}).encode()
                with patch.object(transport, "http_get", return_value=payload):
                    outcome = collect.timed_fetch(
                        fetch_hn, "agent", utc(2026, 8, 8), utc(2026, 8, 9))
                result = outcome.result
                self.assertIsNotNone(result)
                self.assertEqual([item["title"] for item in result.items], [valid["title"]])
                self.assertEqual(result.dated_entries, expected_dated)
                self.assertEqual(result.parsed_entries, expected_parsed)
                self.assertEqual(result.undated, expected_parsed - expected_dated)
                status = collect.source_status("hacker_news", "agent", "news", outcome)
                self.assertEqual(status["status"], "error")
                self.assertEqual(status["error_type"], "MalformedEntries")
                self.assertIn("1 malformed entries", status["message"])
                self.assertTrue(status["http_success"])

    def test_partial_response_is_valid_v7_corpus_and_checker_requires_health(self):
        import eval_briefing
        from news_fetch.config import Sources

        payload = {"hits": [
            {"objectID": "1", "title": "AI agent release", "url": "https://example.com/agent",
             "created_at_i": int(utc(2026, 8, 8, 12).timestamp()), "points": 30},
            {"created_at_i": "invalid date"},
            {"objectID": "2", "title": "AI tools", "created_at_i": int(utc(2026, 8, 8).timestamp()),
             "points": "bad engagement"},
            "not an object",
        ]}
        sources = Sources(("news",), {}, "news", ["agent"], "news", [])
        corpus = collect.new_corpus(sources, utc(2026, 8, 9), utc(2026, 8, 8), 24, 25, 60, None)
        with patch.object(transport, "http_get", return_value=json.dumps(payload).encode()):
            undated = collect.fetch_all_sources(corpus, sources, utc(2026, 8, 8), utc(2026, 8, 9), 24)
        used_bytes, tokens = curation.curate_categories(corpus, undated, 25, 60)
        corpus["context_budget"] = curation.context_budget_report(corpus["processing"], used_bytes, tokens)
        collect.record_source_health(corpus)
        self.assertEqual(corpus["schema_version"], 7)
        self.assertEqual(corpus_schema.validate_corpus(corpus), [])
        self.assertEqual(len(corpus["categories"]["news"]), 1)
        self.assertEqual(corpus["processing"]["news"]["undated_dropped"], 1)
        self.assertEqual(corpus["sources"][0]["retained_entries"], 1)
        self.assertEqual(corpus["errors"][0]["error_type"], "MalformedEntries")
        self.assertTrue(corpus_schema.corpus_health_degraded(corpus))
        checks = {finding.check for finding in eval_briefing.check_corpus_health_reported({}, corpus)}
        self.assertIn("corpus_health_missing", checks)
        self.assertIn("failed_source_unnamed", checks)
        self.assertIn("undated_source_unnamed", checks)

    def test_entirely_malformed_hits_are_errors_even_with_no_dates(self):
        payload = json.dumps({"hits": [[], {"created_at_i": "bad"}]}).encode()
        with patch.object(transport, "http_get", return_value=payload):
            outcome = collect.timed_fetch(fetch_hn, "agent", utc(2026, 8, 8), utc(2026, 8, 9))
        status = collect.source_status("hacker_news", "agent", "news", outcome)
        self.assertEqual(status["status"], "error")
        self.assertEqual(status["parsed_entries"], 1)
        self.assertEqual(status["dated_entries"], 0)
        self.assertEqual(outcome.result.malformed_entries, 2)

    def test_invalid_envelopes_and_json_remain_whole_source_failures(self):
        for payload in (b'broken json', b'[]', b'{"hits": {}}'):
            with self.subTest(payload=payload):
                with patch.object(transport, "http_get", return_value=payload):
                    outcome = collect.timed_fetch(
                        fetch_hn, "agent", utc(2026, 8, 8), utc(2026, 8, 9))
                self.assertIsNone(outcome.result)
                self.assertEqual(collect.source_status(
                    "hacker_news", "agent", "news", outcome)["status"], "error")

    def test_counts_hits_with_no_usable_timestamp(self):
        """A hit without created_at_i is counted as undated without raising."""
        payload = {"hits": [
            {"objectID": "1", "title": "No date", "points": 99},
            {"objectID": "2", "title": "Dated", "url": "https://ex.com/a",
             "created_at_i": 1786204800, "points": 99, "num_comments": 1},
        ]}
        with patch.object(transport, "http_get", return_value=json.dumps(payload).encode()):
            result = fetch_hn("agent", utc(2026, 8, 8), utc(2026, 8, 9))
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.undated, 1)


class ParseFeedXmlTest(unittest.TestCase):
    """ElementTree expands entities, so the DOCTYPE is the thing to refuse."""

    BILLION_LAUGHS = (
        b'<?xml version="1.0"?>\n'
        b'<!DOCTYPE lolz [ <!ENTITY lol "lol">\n'
        b' <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">\n'
        b' <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">\n'
        b' <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>\n'
        b'<rss><item><title>&lol3;</title></item></rss>'
    )

    def test_rejects_entity_expansion_payload(self):
        with self.assertRaises(ValueError):
            parse_feed_xml(self.BILLION_LAUGHS)

    def test_rejects_external_entity_declaration(self):
        payload = (b'<?xml version="1.0"?><!DOCTYPE r ['
                   b'<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>')
        with self.assertRaises(ValueError):
            parse_feed_xml(payload)

    def test_rejects_encoded_doctype_declarations(self):
        document = ('<?xml version="1.0" encoding="{encoding}"?>'
                    '<!DOCTYPE r [<!ENTITY x "expanded">]>'
                    '<rss><item><title>&x;</title></item></rss>')
        cases = (
            ("UTF-16", "utf-16"),
            ("UTF-16", "utf-16-le"),
            ("UTF-16", "utf-16-be"),
            ("UTF-32", "utf-32"),
            ("ISO-8859-1", "iso-8859-1"),
        )
        for declaration, codec in cases:
            with self.subTest(encoding=declaration), self.assertRaises(ValueError):
                parse_feed_xml(document.format(encoding=declaration).encode(codec))

    def test_rejects_utf32_entity_expansion_payload(self):
        payload = self.BILLION_LAUGHS.decode("utf-8").replace(
            '<?xml version="1.0"?>',
            '<?xml version="1.0" encoding="UTF-32"?>',
        ).encode("utf-32")
        with self.assertRaises(ValueError):
            parse_feed_xml(payload)

    def test_parses_bom_marked_utf32_in_both_byte_orders(self):
        template = (
            '<?xml version="1.0" encoding="{encoding}"?>'
            '<rss><channel><item><title>ok</title></item></channel></rss>'
        )
        cases = (
            ("UTF-32", "utf-32"),
            ("UTF-32LE", "utf-32-le"),
            ("UTF-32BE", "utf-32-be"),
        )
        for declaration, codec in cases:
            text = template.format(encoding=declaration)
            if codec == "utf-32":
                payload = text.encode(codec)
            elif codec.endswith("le"):
                payload = b"\xff\xfe\x00\x00" + text.encode(codec)
            else:
                payload = b"\x00\x00\xfe\xff" + text.encode(codec)
            with self.subTest(codec=codec):
                self.assertEqual(parse_feed_xml(payload).find(".//title").text, "ok")

    def test_rejects_utf32_with_contradictory_declaration_or_invalid_bytes(self):
        contradictory = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<rss><channel /></rss>'
        ).encode("utf-32")
        with self.assertRaisesRegex(ValueError, "contradicts"):
            parse_feed_xml(contradictory)
        with self.assertRaises(UnicodeDecodeError):
            parse_feed_xml(b"\xff\xfe\x00\x00\x3c\x00\x00")

    def test_entity_reference_without_a_doctype_cannot_expand(self):
        """Without a declaration expat rejects the reference outright."""
        with self.assertRaises(ET.ParseError):
            parse_feed_xml(b"<rss><item><title>&lol3;</title></item></rss>")

    def test_parses_an_ordinary_feed(self):
        payload = (b'<?xml version="1.0"?>\n'
                   b'<rss><channel><item><title>Hi &amp; bye</title></item></channel></rss>')
        self.assertEqual(parse_feed_xml(payload).find(".//title").text, "Hi & bye")

    def test_tolerates_byte_order_mark_and_leading_comment(self):
        payload = (b'\xef\xbb\xbf<?xml version="1.0"?><!-- generated -->'
                   b'<rss><item><title>ok</title></item></rss>')
        self.assertEqual(parse_feed_xml(payload).find(".//title").text, "ok")

    def test_doctype_inside_article_text_is_not_a_declaration(self):
        payload = b"<rss><item><title>The &lt;!DOCTYPE html&gt; tag</title></item></rss>"
        self.assertIn("DOCTYPE", parse_feed_xml(payload).find(".//title").text)


class UndatedAccountingTest(unittest.TestCase):
    """A feed that changes date format must not look like a healthy feed."""

    FEED = (b'<rss><channel>'
            b'<item><title>Good</title><link>https://ex.com/a</link>'
            b'<pubDate>Sat, 08 Aug 2026 12:00:00 GMT</pubDate></item>'
            b'<item><title>Broken date</title><link>https://ex.com/b</link>'
            b'<pubDate>yesterday-ish</pubDate></item>'
            b'<item><title>No date at all</title><link>https://ex.com/c</link></item>'
            b'</channel></rss>')

    def test_fetch_rss_counts_unparseable_dates_separately(self):
        with patch.object(transport, "http_get", return_value=self.FEED):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 8, 1), utc(2026, 8, 9)
            )
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.undated, 2)

    def test_stale_items_are_not_counted_as_undated(self):
        """Too old and unparseable are different failures."""
        with patch.object(transport, "http_get", return_value=self.FEED):
            result = rss.fetch_rss(
                "Test", "https://ex.com/feed", utc(2026, 9, 1), utc(2026, 9, 2)
            )
        self.assertEqual(result.items, [])
        self.assertEqual(result.undated, 2)

    def test_undated_count_reaches_the_processing_stats(self):
        _, stats = prepare_category([], undated_dropped=4)
        self.assertEqual(stats["undated_dropped"], 4)

    def test_every_fetched_item_is_accounted_for(self):
        """Kept plus post-date-processing drops equals fetched; undated is separate."""
        items = [
            {"title": f"Story {n}", "url": f"https://ex.com/{n}",
             "published": f"2026-08-08T{n:02d}:00:00+00:00", "source": "NPR Politics"}
            for n in range(1, 10)
        ]
        items.append(dict(items[0], title="Story 1"))  # duplicate title
        kept, stats = prepare_category(items, source_cap=5, category_cap=8)
        self.assertEqual(len(kept), stats["kept"])
        self.assertEqual(
            stats["kept"] + stats["relevance_dropped"] + stats["duplicates_dropped"]
            + stats["source_cap_dropped"] + stats["category_cap_dropped"]
            + stats["field_budget_dropped"] + stats["source_budget_dropped"]
            + stats["global_budget_dropped"],
            stats["fetched"])


class PositiveIntTest(unittest.TestCase):
    def test_accepts_positive_values(self):
        self.assertEqual(positive_int("24"), 24)

    def test_rejects_zero_negative_and_non_numeric_values(self):
        for value in ("0", "-1", "nope"):
            with (self.subTest(value=value),
                  self.assertRaises(fetch_news.argparse.ArgumentTypeError)):
                positive_int(value)


class UtcTimestampTest(unittest.TestCase):
    def test_normalizes_an_explicit_offset(self):
        self.assertEqual(
            fetch_news.utc_timestamp("2026-08-20T00:00:00-04:00"),
            utc(2026, 8, 20, 4),
        )

    def test_rejects_naive_and_malformed_values(self):
        for value in ("2026-08-20T00:00:00", "not-a-timestamp"):
            with self.subTest(value=value), self.assertRaises(
                fetch_news.argparse.ArgumentTypeError
            ):
                fetch_news.utc_timestamp(value)


class RedditRssTest(unittest.TestCase):
    def test_fetch_url_uses_the_covering_top_bucket(self):
        """`--hours` must reach Reddit too; DST windows run 23-25 hours."""
        empty_feed = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        for hours, bucket in ((23, "day"), (DEFAULT_WINDOW_HOURS, "day"), (25, "week")):
            with (self.subTest(hours=hours),
                  patch.object(transport, "http_get", return_value=empty_feed) as get):
                self.assertEqual(reddit.fetch_reddit_rss(
                    "ClaudeAI", utc(2026, 8, 8), utc(2026, 8, 9), hours
                ).items, [])
                url = get.call_args.args[0]
                self.assertIn(f"t={bucket}", url)
                self.assertIn("limit=25", url)

    def test_rate_limit_is_not_retried(self):
        """A 429 falls straight through to Arctic Shift instead of sleeping."""
        error = urllib.error.HTTPError(
            "https://reddit.test", 429, "Too Many Requests", {}, None
        )
        self.addCleanup(error.close)
        with (patch.object(transport, "http_get", side_effect=error) as get,
              self.assertRaises(urllib.error.HTTPError)):
            reddit.fetch_reddit_rss(
                "ClaudeAI", utc(2026, 8, 8), utc(2026, 8, 9), DEFAULT_WINDOW_HOURS
            )
        get.assert_called_once()

    def test_excludes_entries_after_the_fixed_snapshot(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b'<entry><title>At boundary</title><link href="https://ex.com/at"/>'
                b'<updated>2026-08-09T00:00:00Z</updated></entry>'
                b'<entry><title>After boundary</title><link href="https://ex.com/after"/>'
                b'<updated>2026-08-09T00:00:01Z</updated></entry>'
                b'</feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = reddit.fetch_reddit_rss(
                "ClaudeAI", utc(2026, 8, 8), utc(2026, 8, 9), DEFAULT_WINDOW_HOURS
            )

        self.assertEqual(result.items, [])

    def test_rss_filters_removed_posts(self):
        feed = (b'<feed xmlns="http://www.w3.org/2005/Atom">'
                b'<entry><title>Kept</title><link href="https://ex.com/kept"/>'
                b'<updated>2026-08-08T12:00:00Z</updated>'
                b'<content type="html">'
                b'&lt;div class="md"&gt;body&lt;/div&gt;</content></entry>'
                b'<entry><title>Removed post</title><link href="https://ex.com/gone"/>'
                b'<updated>2026-08-08T12:00:00Z</updated>'
                b'<content type="html">'
                b'&lt;div class="md"&gt;[removed]&lt;/div&gt;</content></entry>'
                b'</feed>')
        with patch.object(transport, "http_get", return_value=feed):
            result = reddit.fetch_reddit_rss(
                "ClaudeAI", utc(2026, 8, 8), utc(2026, 8, 9), DEFAULT_WINDOW_HOURS
            )

        self.assertEqual([item["title"] for item in result.items], ["Kept"])
        self.assertEqual(result.filtered_entries, 1)


class RedditFallbackTest(unittest.TestCase):
    CUTOFF = utc(2026, 8, 8)
    WINDOW_END = utc(2026, 8, 9)

    def result(self, title="Post"):
        return model.FetchResult([{
            "title": title,
            "url": "https://www.reddit.com/r/ClaudeCode/comments/abc123/",
            "published": "2026-08-08T12:00:00+00:00",
            "source": "r/ClaudeCode",
        }], 1, 1, 0)

    def test_rss_result_skips_both_fallbacks(self):
        with (patch.object(reddit, "fetch_reddit_rss", return_value=self.result("RSS")),
              patch.object(reddit, "fetch_reddit_arctic_shift") as arctic,
              patch.object(reddit, "fetch_reddit_scrapecreators") as authenticated):
            result = fetch_reddit(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
            )
        self.assertEqual(result.items[0]["title"], "RSS")
        arctic.assert_not_called()
        authenticated.assert_not_called()

    def test_arctic_shift_recovers_an_rss_error_without_spending_a_credit(self):
        error = urllib.error.HTTPError(
            "https://reddit.test", 429, "Too Many Requests", {}, None
        )
        self.addCleanup(error.close)
        with (patch.object(reddit, "fetch_reddit_rss", side_effect=error),
              patch.object(reddit, "fetch_reddit_arctic_shift",
                           return_value=self.result("Arctic")) as arctic,
              patch.object(reddit, "fetch_reddit_scrapecreators") as authenticated):
            result = fetch_reddit(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
            )
        self.assertEqual(result.items[0]["title"], "Arctic")
        arctic.assert_called_once()
        authenticated.assert_not_called()

    def test_authenticated_fallback_runs_only_after_both_free_paths_are_empty(self):
        empty = model.FetchResult([], 0, 0, 0)
        with (patch.object(reddit, "fetch_reddit_rss", return_value=empty),
              patch.object(reddit, "fetch_reddit_arctic_shift", return_value=empty),
              patch.object(reddit, "fetch_reddit_scrapecreators",
                           return_value=self.result("Authenticated")) as authenticated):
            result = fetch_reddit(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
            )
        self.assertEqual(result.items[0]["title"], "Authenticated")
        authenticated.assert_called_once_with(
            "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
        )

    def test_missing_key_returns_the_last_free_empty_result(self):
        rss_empty = model.FetchResult([], 3, 1, 0)
        arctic_empty = model.FetchResult([], 0, 0, 0)
        with (patch.object(reddit, "fetch_reddit_rss", return_value=rss_empty),
              patch.object(reddit, "fetch_reddit_arctic_shift", return_value=arctic_empty),
              patch.object(reddit, "fetch_reddit_scrapecreators") as authenticated):
            result = fetch_reddit(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24
            )
        self.assertEqual(result, arctic_empty)
        authenticated.assert_not_called()

    def test_authenticated_failure_preserves_a_valid_free_empty_result(self):
        rss_empty = model.FetchResult([], 3, 1, 0)
        arctic_empty = model.FetchResult([], 0, 0, 0)
        with (patch.object(reddit, "fetch_reddit_rss", return_value=rss_empty),
              patch.object(reddit, "fetch_reddit_arctic_shift", return_value=arctic_empty),
              patch.object(reddit, "fetch_reddit_scrapecreators",
                           side_effect=TimeoutError("authenticated provider down"))):
            result = fetch_reddit(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
            )
        self.assertEqual(result, arctic_empty)

    def test_all_free_transport_failures_remain_an_error_without_a_key(self):
        with (patch.object(reddit, "fetch_reddit_rss", side_effect=OSError("rss down")),
              patch.object(reddit, "fetch_reddit_arctic_shift",
                           side_effect=TimeoutError("archive down"))):
            with self.assertRaisesRegex(RuntimeError, "RSS.*Arctic Shift"):
                fetch_reddit("ClaudeCode", self.CUTOFF, self.WINDOW_END, 24)

    def test_arctic_shift_uses_exact_window_and_canonical_reddit_destinations(self):
        payload = json.dumps({"data": [{
            "id": "ABC123",
            "title": "Fresh &amp; useful",
            "selftext": "body",
            "score": 2,
            "created_utc": self.CUTOFF.timestamp() + 3600,
            "url": "https://attacker.example/not-used",
        }, {
            "id": "low456",
            "title": "Archived at score one",
            "selftext": "still useful",
            "score": 1,
            "created_utc": self.CUTOFF.timestamp() + 7200,
        }, {
            "id": "old123",
            "title": "Outside fixed window",
            "created_utc": self.CUTOFF.timestamp() - 1,
        }]}).encode()
        fractional_end = self.WINDOW_END + timedelta(microseconds=1)
        with patch.object(transport, "http_get", return_value=payload) as get:
            result = reddit.fetch_reddit_arctic_shift(
                "ClaudeCode", self.CUTOFF, fractional_end
            )
        self.assertEqual(
            [item["title"] for item in result.items],
            ["Fresh & useful", "Archived at score one"],
        )
        self.assertEqual(
            result.items[0]["url"],
            "https://www.reddit.com/r/ClaudeCode/comments/abc123/",
        )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(get.call_args.args[0]).query)
        self.assertEqual(query["after"], [str(int(self.CUTOFF.timestamp()))])
        self.assertEqual(query["before"], [str(int(self.WINDOW_END.timestamp()) + 1)])
        self.assertEqual(query["limit"], [str(reddit.REDDIT_FALLBACK_LIMIT)])
        self.assertEqual(
            query["fields"],
            ["id,title,selftext,created_utc,subreddit,score,num_comments"],
        )

    def test_scrapecreators_filters_removed_and_low_score_posts(self):
        payload = json.dumps({"success": True, "posts": [{
            "post_id": "t3_fresh1",
            "title": "Fresh",
            "selftext": "Useful body",
            "score": 2,
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_deluser1",
            "title": "Deleted author",
            "selftext": "intact body",
            "author": "[deleted]",
            "score": 5,
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_removed1",
            "title": "Removed body",
            "selftext": "[removed]",
            "score": 20,
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_mod1",
            "title": "Moderator removed",
            "score": 20,
            "removed_by_category": "moderator",
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_low1",
            "title": "Low score",
            "score": 1,
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_stringlow1",
            "title": "Low signed string score",
            "score": "-1",
            "created_at_iso": "2026-08-08T12:00:00Z",
        }, {
            "post_id": "t3_future1",
            "title": "Future",
            "score": 20,
            "created_at_iso": "2026-08-09T00:00:01Z",
        }]}).encode()
        with patch.object(transport, "scrapecreators_get", return_value=payload) as get:
            result = reddit.fetch_reddit_scrapecreators(
                "ClaudeCode", self.CUTOFF, self.WINDOW_END, 24, "secret"
            )
        self.assertEqual(
            [item["title"] for item in result.items], ["Fresh", "Deleted author"]
        )
        self.assertEqual(result.items[0]["summary"], "Useful body")
        self.assertEqual(get.call_args.args[1], "secret")
        self.assertNotIn("secret", get.call_args.args[0])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(get.call_args.args[0]).query)
        self.assertEqual(query["sort"], ["top"])
        self.assertEqual(query["timeframe"], ["day"])

    def test_reddit_json_keeps_posts_when_score_is_unknown(self):
        published = "2026-08-08T12:00:00Z"
        posts = [{
            "id": "missing1",
            "title": "Missing score",
            "created_at_iso": published,
        }, {
            "id": "invalid1",
            "title": "Invalid score",
            "score": "hidden",
            "created_at_iso": published,
        }, {
            "id": "string2",
            "title": "String score",
            "score": "2",
            "created_at_iso": published,
        }, {
            "id": "huge1",
            "title": "Huge score",
            "score": 10 ** 1000,
            "created_at_iso": published,
        }, {
            "id": "quotedhuge1",
            "title": "Quoted huge score",
            "score": "9" * 5000,
            "created_at_iso": published,
        }]

        result = reddit._reddit_json_result(
            posts, "ClaudeCode", self.CUTOFF, self.WINDOW_END
        )

        self.assertEqual(
            [item["title"] for item in result.items],
            [
                "Missing score",
                "Invalid score",
                "String score",
                "Huge score",
                "Quoted huge score",
            ],
        )


class SortItemsTest(unittest.TestCase):
    """Ordering must mean the same thing for every source in the corpus."""

    def test_orders_newest_first(self):
        items = [
            {"title": "older", "published": "2026-08-07T10:00:00+00:00"},
            {"title": "newest", "published": "2026-08-08T12:00:00+00:00"},
            {"title": "middle", "published": "2026-08-08T09:00:00+00:00"},
        ]
        self.assertEqual([i["title"] for i in sort_items(items)],
                         ["newest", "middle", "older"])

    def test_engagement_does_not_outrank_recency(self):
        """A newer unscored item sorts ahead of an older high-engagement item."""
        items = [
            {"title": "reddit today", "published": "2026-08-08T12:00:00+00:00"},
            {"title": "hn last week", "published": "2026-08-01T12:00:00+00:00",
             "points": 900, "comments": 400},
        ]
        self.assertEqual([i["title"] for i in sort_items(items)],
                         ["reddit today", "hn last week"])

    def test_orders_by_instant_not_iso_string_spelling(self):
        items = [
            {"title": "earlier", "published": "2026-08-08T10:00:00+02:00"},
            {"title": "later", "published": "2026-08-08T09:30:00+00:00"},
        ]
        self.assertEqual([i["title"] for i in sort_items(items)],
                         ["later", "earlier"])

    def test_invalid_timestamps_sort_last_for_schema_validation(self):
        items = [
            {"title": "malformed", "published": "yesterday"},
            {"title": "valid", "published": "2026-08-08T09:30:00+00:00"},
            {"title": "naive", "published": "2026-08-08T10:00:00"},
        ]
        self.assertEqual(sort_items(items)[0], items[1])

    def test_items_without_engagement_are_not_demoted(self):
        items = [
            {"title": "no points", "published": "2026-08-08T12:00:00+00:00"},
            {"title": "many points", "published": "2026-08-08T11:00:00+00:00",
             "points": 500},
        ]
        self.assertEqual(sort_items(items)[0]["title"], "no points")

    def test_does_not_mutate_the_input(self):
        items = [{"title": "a", "published": "2026-08-07T10:00:00+00:00"},
                 {"title": "b", "published": "2026-08-08T10:00:00+00:00"}]
        sort_items(items)
        self.assertEqual([i["title"] for i in items], ["a", "b"])

    def test_handles_an_empty_category(self):
        self.assertEqual(sort_items([]), [])


class MainFailureModeTest(unittest.TestCase):
    def test_fixed_window_end_is_normalized_and_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {},
                "hn_category": "news",
                "hn_queries": ["agent tools"],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            item = {
                "title": "Historical agent release",
                "url": "https://example.com/agent",
                "published": "2026-08-19T12:00:00+00:00",
                "source": "Hacker News",
                "query": "agent tools",
            }
            argv = [
                "fetch_news.py",
                "--sources", str(sources),
                "--window-end", "2026-08-20T00:00:00-04:00",
                "-o", str(output),
            ]
            with (
                patch.object(fetch_news.sys, "argv", argv),
                patch.object(
                    collect,
                    "fetch_hn",
                    return_value=model.FetchResult([item], 1, 1, 0),
                ) as fetch,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = fetch_news.main()

            self.assertEqual(result, 0)
            corpus = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(corpus["generated_at"], "2026-08-20T04:00:00+00:00")
            self.assertEqual(corpus["cutoff"], "2026-08-19T04:00:00+00:00")
            fetch.assert_called_once_with(
                "agent tools",
                utc(2026, 8, 19, 4),
                utc(2026, 8, 20, 4),
            )

    def test_explicit_calendar_window_records_report_date_and_dst_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {},
                "hn_category": "news",
                "hn_queries": ["agent tools"],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            item = {
                "title": "Agent tools DST-day release",
                "url": "https://example.com/dst",
                "published": "2026-11-01T12:00:00+00:00",
                "source": "Hacker News",
                "query": "agent tools",
            }
            argv = [
                "fetch_news.py",
                "--sources", str(sources),
                "--window-start", "2026-11-01T00:00:00-04:00",
                "--window-end", "2026-11-02T00:00:00-05:00",
                "--report-date", "2026-11-01",
                "-o", str(output),
            ]
            with (
                patch.object(fetch_news.sys, "argv", argv),
                patch.object(
                    collect,
                    "fetch_hn",
                    return_value=model.FetchResult([item], 1, 1, 0),
                ) as fetch,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                result = fetch_news.main()

            self.assertEqual(result, 0)
            corpus = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(corpus["report_date"], "2026-11-01")
            self.assertEqual(corpus["window_hours"], 25)
            self.assertEqual(corpus["cutoff"], "2026-11-01T04:00:00+00:00")
            self.assertEqual(corpus["generated_at"], "2026-11-02T05:00:00+00:00")
            fetch.assert_called_once_with(
                "agent tools",
                utc(2026, 11, 1, 4),
                utc(2026, 11, 2, 5),
            )

    def test_historical_source_without_window_entries_is_quiet(self):
        # Valid, dated entries exist; they are simply all outside the window.
        # That is a low-cadence source, not a broken one, so it is `quiet`
        # rather than `empty` and stays out of the failed-source contract.
        outcome = model.TimedFetchResult(
            model.FetchResult([], parsed_entries=25, dated_entries=25, filtered_entries=0),
            None,
            None,
            12,
            True,
        )
        status = collect.source_status("rss", "Example", "news", outcome)
        self.assertEqual(status["status"], "quiet")
        self.assertEqual(status["error_type"], "NoWindowEntries")

    def test_fully_filtered_source_reports_a_distinct_quiet_reason(self):
        outcome = model.TimedFetchResult(
            model.FetchResult(
                [], parsed_entries=25, dated_entries=25, filtered_entries=25
            ),
            None,
            None,
            12,
            True,
        )
        status = collect.source_status("reddit", "ClaudeCode", "news", outcome)
        self.assertEqual(status["status"], "quiet")
        self.assertEqual(status["error_type"], "EntriesFiltered")
        self.assertIn("25 filtered as removed or low-score", status["message"])

    def test_markdown_digest_omits_mutable_hn_points(self):
        with tempfile.TemporaryDirectory() as directory:
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {},
                "hn_category": "news",
                "hn_queries": ["agent tools"],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            hn_result = model.FetchResult([{
                "title": "AI coding agent",
                "url": "https://example.com/hn",
                "discussion": "https://news.ycombinator.com/item?id=1",
                "published": datetime.now(timezone.utc).isoformat(),
                "source": "Hacker News",
                "query": "agent tools",
                "points": 32,
                "comments": 25,
            }], 1, 1, 0)
            argv = ["fetch_news.py", "--sources", str(sources), "--markdown"]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_hn", return_value=hn_result),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO())):
                result = fetch_news.main()
            self.assertEqual(result, 0)
            self.assertIn("AI coding agent", stdout.getvalue())
            self.assertNotIn("32 pts", stdout.getvalue())

    def test_empty_exception_message_is_recorded_as_a_source_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {"news": [["Broken Feed", "https://example.com/feed"]]},
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_rss", side_effect=ValueError()),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO())):
                result = fetch_news.main()
            self.assertEqual(result, 1)
            # A failed fetch must not leave a corpus on disk (it would validate
            # and be published/reused as if the fetch succeeded); the value
            # still goes to stdout for inspection.
            self.assertFalse(output.exists())
            corpus = json.loads(stdout.getvalue())
            self.assertEqual(corpus["errors"][0]["source_type"], "rss")
            self.assertEqual(corpus["errors"][0]["source_id"], "Broken Feed")
            self.assertEqual(corpus["errors"][0]["error_type"], "ValueError")
            self.assertEqual(corpus["sources"][0]["status"], "error")
            self.assertEqual(corpus["sources"][0]["message"], "ValueError")

    def test_failed_fetch_removes_a_pre_existing_output_file(self):
        # A stale corpus left at the output path by a prior run is
        # indistinguishable downstream (publication, backfill, site corpora)
        # from this run's output, so a failed fetch must delete it rather
        # than merely decline to overwrite it.
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            output.write_text('{"stale": "prior corpus"}', encoding="utf-8")
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {"news": [["Broken Feed", "https://example.com/feed"]]},
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_rss", side_effect=ValueError()),
                  redirect_stdout(io.StringIO()),
                  redirect_stderr(io.StringIO())):
                result = fetch_news.main()
            self.assertEqual(result, 1)
            self.assertFalse(output.exists())

    def test_empty_corpus_is_not_written_and_returns_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["empty"],
                "rss_feeds": {
                    "empty": [["Empty Feed", "https://example.com/feed"]],
                },
                "hn_category": "empty",
                "hn_queries": [],
                "reddit_category": "empty",
                "subreddits": [],
            }), encoding="utf-8")
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_rss",
                               return_value=model.FetchResult([], 0, 0, 0)),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                result = fetch_news.main()
            self.assertEqual(result, 1)
            self.assertIn("no usable items", stderr.getvalue())
            # The zero-item corpus is schema-valid, so it must not be left on
            # disk where publication and backfill would treat it as a good run.
            self.assertFalse(output.exists())
            corpus = json.loads(stdout.getvalue())
            self.assertEqual(sum(map(len, corpus["categories"].values())), 0)

    def test_community_sources_use_their_configured_destinations(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["from_hn", "from_reddit"],
                "rss_feeds": {},
                "hn_category": "from_hn",
                "hn_queries": ["agent tools"],
                "reddit_category": "from_reddit",
                "subreddits": ["LocalLLaMA"],
            }), encoding="utf-8")
            published = datetime.now(timezone.utc).isoformat()
            hn_result = model.FetchResult([{
                "title": "AI coding agent",
                "url": "https://example.com/hn",
                "published": published,
                "source": "Hacker News",
                "query": "agent tools",
            }], 1, 1, 0)
            reddit_result = model.FetchResult([{
                "title": "Local model release",
                "url": "https://example.com/reddit",
                "published": published,
                "source": "r/LocalLLaMA",
            }], 1, 1, 0)
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_hn", return_value=hn_result),
                  patch.object(collect, "fetch_reddit", return_value=reddit_result),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                result = fetch_news.main()
            self.assertEqual(result, 0)
            corpus = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual([item["source"] for item in corpus["categories"]["from_hn"]],
                             ["Hacker News"])
            self.assertEqual([item["source"] for item in corpus["categories"]["from_reddit"]],
                             ["r/LocalLLaMA"])
            self.assertGreaterEqual(corpus["fetch_duration_ms"], 0)
            self.assertEqual(
                [(status["source_type"], status["source_id"], status["status"],
                  status["retained_entries"])
                 for status in corpus["sources"]],
                [("hacker_news", "agent tools", "ok", 1),
                 ("reddit", "LocalLLaMA", "ok", 1)],
            )
            self.assertTrue(all(status["duration_ms"] >= 0
                                for status in corpus["sources"]))
            self.assertTrue(all(status["retained_bytes"] >= 0
                                and status["estimated_tokens"] >= 0
                                for status in corpus["sources"]))
            self.assertEqual(
                corpus["context_budget"]["used_bytes"],
                sum(stats["context_bytes"] for stats in corpus["processing"].values()))
            self.assertLessEqual(
                corpus["context_budget"]["used_bytes"],
                corpus["context_budget"]["global_max_bytes"])

    def test_reddit_source_cap_is_lower_than_other_sources_in_the_same_category(self):
        """A handful of subreddits must not fill the category cap alone."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["dev_community"],
                "rss_feeds": {"dev_community": [["Vendor Feed", "https://example.com/f.xml"]]},
                "hn_category": "dev_community",
                "hn_queries": [],
                "reddit_category": "dev_community",
                "subreddits": ["ClaudeAI"],
            }), encoding="utf-8")
            published = datetime.now(timezone.utc).isoformat()
            reddit_result = model.FetchResult([
                {
                    "title": f"Reddit post {n}",
                    "url": f"https://example.com/reddit/{n}",
                    "published": published,
                    "source": "r/ClaudeAI",
                }
                for n in range(curation.REDDIT_SOURCE_CAP + 5)
            ], curation.REDDIT_SOURCE_CAP + 5, curation.REDDIT_SOURCE_CAP + 5, 0)
            rss_result = model.FetchResult([{
                "title": "Vendor release",
                "url": "https://example.com/vendor",
                "published": published,
                "source": "Vendor Feed",
            }], 1, 1, 0)
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_rss", return_value=rss_result),
                  patch.object(collect, "fetch_reddit", return_value=reddit_result),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                result = fetch_news.main()
            self.assertEqual(result, 0)
            corpus = json.loads(output.read_text(encoding="utf-8"))
            kept = corpus["categories"]["dev_community"]
            self.assertEqual(
                sum(item["source"] == "r/ClaudeAI" for item in kept),
                curation.REDDIT_SOURCE_CAP)
            self.assertEqual(sum(item["source"] == "Vendor Feed" for item in kept), 1)

    def test_quiet_source_is_excluded_from_errors_and_failed_sources(self):
        """A feed with valid, dated entries all outside the window is quiet,
        not failed (issue #172): it must not appear in `errors`."""
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["news"],
                "rss_feeds": {"news": [["Quiet Feed", "https://example.com/feed"]]},
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            }), encoding="utf-8")
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            quiet_result = model.FetchResult([], parsed_entries=5, dated_entries=5, filtered_entries=0)
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(collect, "fetch_rss", return_value=quiet_result),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                result = fetch_news.main()
            self.assertEqual(result, 1)
            self.assertIn("no usable items", stderr.getvalue())
            self.assertFalse(output.exists())
            corpus = json.loads(stdout.getvalue())
            self.assertEqual(corpus["errors"], [])
            self.assertEqual(corpus["sources"][0]["status"], "quiet")
            self.assertEqual(corpus["sources"][0]["error_type"], "NoWindowEntries")

    def test_successful_but_unrecognized_feed_is_a_structured_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "corpus.json"
            sources = Path(directory) / "sources.json"
            sources.write_text(json.dumps({
                "categories": ["empty"],
                "rss_feeds": {"empty": [["Changed Feed", "https://example.com/feed"]]},
                "hn_category": "empty",
                "hn_queries": [],
                "reddit_category": "empty",
                "subreddits": [],
            }), encoding="utf-8")
            argv = ["fetch_news.py", "--sources", str(sources), "-o", str(output)]
            with (patch.object(fetch_news.sys, "argv", argv),
                  patch.object(transport, "http_get", return_value=b"<html><body>ok</body></html>"),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO())):
                self.assertEqual(fetch_news.main(), 1)
            self.assertFalse(output.exists())
            corpus = json.loads(stdout.getvalue())
            health = corpus["sources"][0]
            self.assertTrue(health["http_success"])
            self.assertEqual(health["parsed_entries"], 0)
            self.assertEqual(health["status"], "empty")
            self.assertEqual(health["error_type"], "EmptySource")
            self.assertEqual(corpus["errors"][0]["source_id"], "Changed Feed")


class PublicIpTest(unittest.TestCase):
    """NAT64/6to4 IPv6 forms can embed a private IPv4 address; the address
    that reaches the socket must be checked, not just the IPv6 wrapper."""

    def test_rejects_addresses_embedded_in_translation_prefixes(self):
        for address in (
            "64:ff9b::7f00:1",         # well-known NAT64 (RFC 6052) embedding 127.0.0.1
            "64:ff9b::a9fe:a9fe",      # well-known NAT64 embedding 169.254.169.254
            "64:ff9b:1::7f00:1",       # local-use NAT64 (RFC 8215) embedding 127.0.0.1
            "64:ff9b:1::a9fe:a9fe",    # local-use NAT64 embedding 169.254.169.254
            # RFC 6052 /48 layout: 127.0.0.1 in bits 48-63/72-87, public suffix
            # in the low 32 bits. The whole local-use /48 is rejected, so the
            # decodable-looking suffix cannot be mistaken for the destination.
            "64:ff9b:1:7f00:0:100:5db8:d822",
            "2002:7f00:0001::",        # 6to4 (RFC 3056) embedding 127.0.0.1
            "2002:a9fe:a9fe::",        # 6to4 embedding 169.254.169.254
            "::7f00:1",                # IPv4-compatible (RFC 4291) embedding 127.0.0.1
            "::a9fe:a9fe",             # IPv4-compatible embedding 169.254.169.254
            "::ffff:0:7f00:1",         # IPv4-translated (RFC 2765) embedding 127.0.0.1
            "::ffff:0:a9fe:a9fe",      # IPv4-translated embedding 169.254.169.254
        ):
            with self.subTest(address=address):
                self.assertFalse(destinations._public_ip(address))

    def test_accepts_a_public_address_embedded_in_the_well_known_nat64_prefix(self):
        self.assertTrue(destinations._public_ip("64:ff9b::5db8:d822"))  # 93.184.216.34


class HttpGetTest(unittest.TestCase):
    PUBLIC = (destinations.ResolvedAddress(2, ("93.184.216.34", 443)),)

    def get(self, results, url="https://example.com/feed"):
        with (patch.object(transport, "_resolve_public_addresses",
                           return_value=self.PUBLIC),
              patch.object(transport, "_request_once", side_effect=results)):
            return transport.http_get(url)

    def test_rejects_oversized_response(self):
        result = transport.HttpResult(200, "OK", {}, b"x" * (MAX_RESPONSE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "response exceeded"):
            self.get([result])
        self.assertEqual(MAX_RESPONSE_BYTES, 5 * 1024 * 1024)

    def test_requests_identify_the_project_and_carry_a_contact_url(self):
        """An operator seeing this traffic must be able to look up who is sending it.

        Every clone polls the same public feeds from a different address, so the
        User-Agent is the only thing tying that traffic back to a project. A bare
        description gives a feed owner nothing to search for and no way to reach
        anyone before resorting to a block.
        """
        captured = []

        def fake_request(*args):
            captured.append(args)
            return transport.HttpResult(200, "OK", {}, b"ok")

        with (patch.object(transport, "_resolve_public_addresses",
                           return_value=self.PUBLIC),
              patch.object(transport, "_request_once", side_effect=fake_request)):
            self.assertEqual(transport.http_get("https://example.com/feed"), b"ok")

        agent = captured[0][-2]
        self.assertIn("news-briefing/", agent)
        self.assertRegex(agent, r"https://github\.com/\S+")

    def test_rejects_non_http_credentials_and_private_literal_destinations(self):
        for url in (
            "file:///etc/passwd",
            "https://user:secret@example.com/feed",
            "http://127.0.0.1/feed",
            "http://169.254.169.254/latest/meta-data",
            "http://[::1]/feed",
            "http://[64:ff9b::7f00:1]/feed",
            "http://[64:ff9b::a9fe:a9fe]/feed",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                transport.http_get(url)

    def test_dns_answers_must_all_be_public(self):
        answers = [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("10.0.0.7", 443)),
        ]
        with patch.object(socket, "getaddrinfo", return_value=answers):
            with self.assertRaisesRegex(ValueError, "non-public address 10.0.0.7"):
                destinations._resolve_public_addresses("example.com", 443)

    def test_request_uses_the_address_from_the_single_dns_resolution(self):
        captured = []

        def fake_request(*args):
            captured.append(args)
            return transport.HttpResult(200, "OK", {}, b"ok")

        with (patch.object(transport, "_resolve_public_addresses",
                           return_value=self.PUBLIC) as resolve,
              patch.object(transport, "_request_once", side_effect=fake_request)):
            self.assertEqual(transport.http_get("https://example.com/feed"), b"ok")
        resolve.assert_called_once_with("example.com", 443)
        self.assertEqual(captured[0][4], self.PUBLIC[0])

    def test_redirect_destination_is_revalidated_and_repinned(self):
        redirect = transport.HttpResult(
            302, "Found", {"Location": "https://cdn.example.net/feed"}, b"")
        ok = transport.HttpResult(200, "OK", {}, b"ok")
        first = self.PUBLIC
        second = (destinations.ResolvedAddress(2, ("93.184.216.35", 443)),)
        with (patch.object(transport, "_resolve_public_addresses",
                           side_effect=[first, second]) as resolve,
              patch.object(transport, "_request_once", side_effect=[redirect, ok])):
            self.assertEqual(transport.http_get("https://example.com/feed"), b"ok")
        self.assertEqual(resolve.call_args_list[1].args, ("cdn.example.net", 443))

    def test_redirect_to_private_destination_is_rejected_before_request(self):
        redirect = transport.HttpResult(
            302, "Found", {"Location": "https://127.0.0.1/admin"}, b"")
        with (patch.object(transport, "_resolve_public_addresses",
                           return_value=self.PUBLIC),
              patch.object(transport, "_request_once", return_value=redirect) as request):
            with self.assertRaisesRegex(ValueError, "non-public"):
                transport.http_get("https://example.com/feed")
        self.assertEqual(request.call_count, 1)

    def test_https_redirect_downgrade_is_rejected_before_second_request(self) -> None:
        redirect = transport.HttpResult(
            302, "Found", {"Location": "http://cdn.example.net/feed"}, b"")
        with (
            patch.object(
                transport, "_resolve_public_addresses", return_value=self.PUBLIC
            ) as resolve,
            patch.object(transport, "_request_once", return_value=redirect) as request,
            self.assertRaisesRegex(ValueError, "HTTPS request cannot redirect to HTTP"),
        ):
            transport.http_get("https://example.com/feed")
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(request.call_count, 1)

    def test_response_body_uses_total_deadline_against_trickle_server(self) -> None:
        class TrickleHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                for _index in range(100):
                    try:
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    time.sleep(0.05)

            def log_message(self, format_string: str, *args: object) -> None:
                del format_string, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrickleHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            address = destinations.ResolvedAddress(
                socket.AF_INET, ("127.0.0.1", port)
            )
            with (
                patch.object(
                    transport, "_resolve_public_addresses", return_value=(address,)
                ),
                self.assertRaisesRegex(TimeoutError, "total deadline"),
            ):
                transport.http_get(
                    f"http://example.com:{port}/trickle", timeout=1
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.assertLess(time.monotonic() - started, 3)

    def test_response_status_and_headers_use_total_deadline_against_trickle_server(
        self,
    ) -> None:
        stop = threading.Event()

        class TrickleHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.close_connection = True
                try:
                    prefix = (
                        b"HTTP/"
                        if self.path == "/trickle-status"
                        else b"HTTP/1.1 200 OK\r\nX-Trickle: "
                    )
                    self.wfile.write(prefix)
                    self.wfile.flush()
                    for _index in range(100):
                        if stop.wait(0.05):
                            return
                        self.wfile.write(b"x")
                        self.wfile.flush()
                    self.wfile.write(b"\r\nContent-Length: 0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, format_string: str, *args: object) -> None:
                del format_string, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrickleHandler)
        server.daemon_threads = False
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            address = destinations.ResolvedAddress(
                socket.AF_INET, ("127.0.0.1", port)
            )
            for path in ("trickle-status", "trickle-headers"):
                started = time.monotonic()
                with (
                    self.subTest(path=path),
                    patch.object(
                        transport,
                        "_resolve_public_addresses",
                        return_value=(address,),
                    ),
                    self.assertRaisesRegex(TimeoutError, "total deadline"),
                ):
                    transport.http_get(
                        f"http://example.com:{port}/{path}", timeout=1
                    )
                self.assertLess(time.monotonic() - started, 2)
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_scrapecreators_key_is_origin_locked_and_redirects_are_refused(self):
        redirect = transport.HttpResult(
            302, "Found", {"Location": "https://attacker.example/collect"}, b"")
        captured = []

        def fake_request(*args):
            captured.append(args)
            return redirect

        with (patch.object(transport, "_resolve_public_addresses",
                           return_value=self.PUBLIC),
              patch.object(transport, "_request_once", side_effect=fake_request)):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                transport.scrapecreators_get(
                    "https://api.scrapecreators.com/v1/reddit/subreddit?subreddit=test",
                    "secret",
                )
            raised.exception.close()
        self.assertEqual(captured[0][-1]["x-api-key"], "secret")
        self.assertEqual(len(captured), 1)
        with self.assertRaisesRegex(ValueError, "only be sent"):
            transport.scrapecreators_get("https://attacker.example/collect", "secret")

    def test_scrapecreators_key_must_be_single_line(self):
        for key in ("", " ", "secret\nforwarded"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                transport.scrapecreators_get(
                    "https://api.scrapecreators.com/v1/reddit/subreddit", key
                )


class FeedConfigurationTest(unittest.TestCase):
    """The fetcher's categories must match the contract, or the corpus it
    writes fails validation before it is ever read."""

    @classmethod
    def setUpClass(cls):
        cls.sources = load_sources(DEFAULT_SOURCES_PATH)

    def test_every_declared_category_has_a_source(self):
        sourced = {
            category for category, feeds in self.sources.rss_feeds.items() if feeds
        }
        if self.sources.hn_queries:
            sourced.add(self.sources.hn_category)
        if self.sources.subreddits:
            sourced.add(self.sources.reddit_category)
        self.assertEqual(sourced, set(self.sources.categories))

    def test_no_feed_url_is_fetched_under_two_categories(self):
        """The same feed under two categories duplicates every item it
        carries, every run. Outlet overlap is a different thing and is
        deliberate — NPR files under politics, national and world — and the
        one-placement rule in the briefing is what resolves that.
        """
        urls = [url for feeds in self.sources.rss_feeds.values() for _, url in feeds]
        self.assertEqual([u for u, n in Counter(urls).items() if n > 1], [])


class SourcesConfigurationTest(unittest.TestCase):
    def write_sources(self, directory, value):
        path = Path(directory) / "sources.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_default_configuration_loads(self):
        sources = load_sources(DEFAULT_SOURCES_PATH)
        self.assertGreater(len(sources.categories), 0)

    def test_rejects_unsafe_feed_urls_before_fetching(self):
        for url in (
            "file:///etc/passwd",
            "http://localhost@127.0.0.1/feed",
            "http://169.254.169.254/latest/meta-data",
        ):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as directory:
                path = self.write_sources(directory, {
                    "categories": ["news"],
                    "rss_feeds": {"news": [["News", url]]},
                    "hn_category": "news", "hn_queries": [],
                    "reddit_category": "news", "subreddits": [],
                })
                with self.assertRaisesRegex(ValueError, "unsafe URL"):
                    load_sources(path)

    def test_source_identifiers_are_single_line_but_may_contain_colons(self):
        cases = (
            ("rss newline", "rss", "News\nAI", "single-line"),
            ("HN newline", "hn", "agent\ncoding", "single-line"),
        )
        for label, route, bad_value, message in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                value = {
                    "categories": ["news"],
                    "rss_feeds": {"news": [["News", "https://example.com/feed.xml"]]},
                    "hn_category": "news",
                    "hn_queries": ["agent"],
                    "reddit_category": "news",
                    "subreddits": [],
                }
                if route == "rss":
                    value["rss_feeds"]["news"][0][0] = bad_value
                else:
                    value["hn_queries"][0] = bad_value
                path = self.write_sources(directory, value)
                with self.assertRaisesRegex(ValueError, message):
                    load_sources(path)

        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news"],
                "rss_feeds": {"news": [["News: AI", "https://example.com/feed.xml"]]},
                "hn_category": "news",
                "hn_queries": ["agent: coding"],
                "reddit_category": "news",
                "subreddits": [],
            })
            loaded = load_sources(path)
            self.assertEqual(loaded.rss_feeds["news"][0][0], "News: AI")
            self.assertEqual(loaded.hn_queries, ["agent: coding"])

    def test_rejects_duplicate_source_ids_before_fetching(self):
        cases = (
            ("rss", {"rss_feeds": {"news": [["Same", "https://ex.com/a"],
                                                 ["Same", "https://ex.com/b"]]}}),
            ("hacker news", {"hn_queries": ["agent", "agent"]}),
            ("reddit", {"subreddits": ["python", "python"]}),
        )
        for label, override in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                value = {
                    "categories": ["news"],
                    "rss_feeds": {"news": [["News", "https://example.com/feed.xml"]]},
                    "hn_category": "news",
                    "hn_queries": ["agent"],
                    "reddit_category": "news",
                    "subreddits": [],
                }
                value.update(override)
                path = self.write_sources(directory, value)
                with self.assertRaisesRegex(ValueError, "duplicate source ID"):
                    load_sources(path)

    def test_rejects_missing_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {"rss_feeds": {}, "hn_queries": []})
            with self.assertRaisesRegex(ValueError, "missing field.*subreddits"):
                load_sources(path)

    def test_configuration_defines_category_order_and_destinations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                # Deliberately differs from rss_feeds key order: the explicit
                # list, not source-map insertion order, controls corpus order.
                "categories": ["policy", "climate"],
                "rss_feeds": {
                    "climate": [["Climate News", "https://example.com/climate.xml"]],
                    "policy": [["Policy News", "https://example.com/policy.xml"]],
                },
                "hn_category": "climate",
                "hn_queries": ["climate tech"],
                "reddit_category": "policy",
                "subreddits": ["climate"],
            })
            sources = load_sources(path)
            self.assertEqual(sources.categories, ("policy", "climate"))
            self.assertEqual(sources.hn_category, "climate")
            self.assertEqual(sources.reddit_category, "policy")

    def test_rejects_undeclared_rss_category(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news"],
                "rss_feeds": {"typo": []},
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            })
            with self.assertRaisesRegex(ValueError, "undeclared categories: typo"):
                load_sources(path)

    def test_rejects_undeclared_hacker_news_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news"],
                "rss_feeds": {"news": []},
                "hn_category": "dev_community",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            })
            with self.assertRaisesRegex(ValueError, "hn_category references undeclared"):
                load_sources(path)

    def test_rejects_duplicate_categories(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news", "news"],
                "rss_feeds": {"news": []},
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            })
            with self.assertRaisesRegex(ValueError, "categories contains a duplicate"):
                load_sources(path)

    def test_rejects_category_without_a_source_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news", "ghost"],
                "rss_feeds": {
                    "news": [["News", "https://example.com/news.xml"]],
                    "ghost": [],
                },
                "hn_category": "news",
                "hn_queries": [],
                "reddit_category": "news",
                "subreddits": [],
            })
            with self.assertRaisesRegex(ValueError, "without a source destination: ghost"):
                load_sources(path)

    def test_invalid_query_shape_is_reported_before_routing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_sources(directory, {
                "categories": ["news"],
                "rss_feeds": {},
                "hn_category": "news",
                "hn_queries": "not-a-list",
                "reddit_category": "news",
                "subreddits": [],
            })
            with self.assertRaisesRegex(ValueError, "hn_queries must be a list"):
                load_sources(path)


if __name__ == "__main__":
    unittest.main()
