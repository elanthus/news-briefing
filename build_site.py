#!/usr/bin/env python3
"""Build a dependency-free static archive from publication-gated briefings."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import importlib
import json
import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import corpus_schema
import eval_briefing
import site_metrics
from agent_runner.integrity import degraded_health_records
from agent_runner.outcomes import ADVISORY_QUALITY_CHECKS, QUALITY_CHECKS
from agent_runner.positions import StoryPosition
from audit_manifest import build_audit_manifest
from publication_failures import (
    FAILURE_MESSAGES,
    MODEL_LABELS,
    GenerationFailure,
    parse_generation_failures,
)
from publication_schema import (
    APPLIED_DECISIONS,
    CONTEXT_FIELDS,
    FINDING_V3_FIELDS,
    INTEGRITY_DECISION_MESSAGES,
    INTEGRITY_REASON_MESSAGES,
    Provenance,
    ReviewFinding,
    generation_seconds,
    parse_finding,
    parse_integrity,
    parse_provenance,
    parse_repair_actions,
    parse_semantic_audit,
    provenance_payload,
)

SIDECAR_FIELDS = {
    "date", "disposition", "findings_count", "degraded_sources", "findings",
    "repair_actions", "generation_failures", "advisory_findings", "provenance",
}
SIDECAR_FIELDS |= {"semantic_audit"}
SIDECAR_FIELDS |= {"integrity"}
HISTORY_FIELDS = SIDECAR_FIELDS | {"markdown"}
HISTORY_SCHEMA_VERSION = 10
PROVIDER_LABELS = {"openrouter": "OpenRouter"}
_position = StoryPosition.from_payload
STORY_ANCHOR = re.compile(r"^<!-- story: ((?:topics|excluded_topics)\..+?\[\d+\]) -->$")
# Wrap the code-owned citation URL after each "🔗" marker in a commonmark
# autolink so it renders as a link even with linkify disabled (see
# _render_markdown). Citations sit on their own line in the body but inline in
# the exclusion log ("- *Title* — reason. 🔗 url"), so match the marker
# anywhere, mirroring the checker's _LINK grammar; prose without the marker
# stays inert.
_CITATION_AUTOLINK = re.compile(r"(🔗\s*(?:HN:\s*)?)(https?://\S+)")
DISPOSITIONS = {
    "blocked",
    "degraded",
    "no_result",
    "ready",
    "rejected",
    "review_required",
}
PAGE_DISPOSITIONS = {"ready", "review_required"}
PUBLICATION_RANK = {"ready": 2, "review_required": 1}
PROJECT_URL = "https://github.com/elanthus/news-briefing"
SITE_URL = "https://elanthus.github.io/news-briefing/"
PROJECT_DESCRIPTION = (
    "A language model writes this daily briefing. Code links each citation to a collected source. "
    "Each edition includes an integrity report showing how much automated review was completed "
    "and what changed before publication."
)
ASSET_SOURCE_DIR = Path(__file__).resolve().parent / "docs" / "images"
# Published asset name -> source file under docs/images. Every page links the
# favicons and share card; briefing pages embed the pipeline diagram.
SITE_ASSETS = {
    "favicon-light.png": "favicon-light.png",
    "favicon-dark.png": "favicon-dark.png",
    "og-card.png": "og-card.png",
    "pipeline.svg": "runtime-pipeline.svg",
}
# One public record per retained date, written beside its integrity report so
# a reader can open a single day's data without the whole seven-day history.
DAY_RECORD_SCHEMA_VERSION = 1


STYLE = """
:root { color-scheme: light dark;
  --bg: #faf9f6; --surface: #ffffff; --text: #1c1c1e; --muted: #5c5c63; --rule: #dcd9d2;
  --strong-rule: #1c1c1e; --accent: #1d5fb0; --chip-bg: #efede8; --chip-text: #38383d;
  --hn: #b4480a; --hn-bg: #fbeee4; --ok: #1b6e38; --ok-bg: #e5f3e9; --warn: #7d5200;
  --warn-bg: #fbf0d6; --bad: #9e2428; --bad-bg: #fbe6e6;
  --serif: Charter, "Bitstream Charter", "Iowan Old Style", "Sitka Text", Cambria, Georgia, serif;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
  font-family: var(--sans); line-height: 1.5; }
@media (prefers-color-scheme: dark) { :root {
  --bg: #131315; --surface: #1c1c1f; --text: #e9e7e2; --muted: #a4a4aa; --rule: #34343a;
  --strong-rule: #8a8a90; --accent: #8fb9f3; --chip-bg: #27272c; --chip-text: #d6d4ce;
  --hn: #f3a56c; --hn-bg: #3a2416; --ok: #82d29f; --ok-bg: #173020; --warn: #f1c86f;
  --warn-bg: #362b12; --bad: #f29c9c; --bad-bg: #3b1b1c; } }
body { background: var(--bg); color: var(--text); overflow-wrap: anywhere; margin: 0 auto;
  max-width: 76rem; padding: 2rem 1.25rem 4rem; }
body:not(.integrity-report) { max-width: 46rem; }
a { color: inherit; text-underline-offset: .18em; }
a:hover { color: var(--accent); }
ul { list-style: none; padding: 0; }
article { padding: 1rem 0; }
.site-header { border-bottom: 1px solid var(--rule); margin-bottom: 1.25rem; padding-bottom: .9rem; }
.site-header p { color: var(--muted); font-size: .9rem; margin: .2rem 0 0; }
.site-name { font-size: 1.05rem; font-weight: 750; letter-spacing: -.01em; text-decoration: none; }
.site-footer { border-top: 1px solid var(--rule); color: var(--muted); font-size: .85rem;
  margin-top: 3rem; padding-top: 1rem; }
.site-links { display: flex; flex-wrap: wrap; gap: .25rem 1rem; font-size: .85rem; font-weight: 600;
  margin-top: .55rem; }
.site-links a { text-decoration: none; }
.site-links a:hover { text-decoration: underline; }
.about { border-top: 2px solid var(--strong-rule); margin-top: 3rem; padding-top: .5rem; }
.about h2 { font-family: var(--serif); font-size: 1.5rem; line-height: 1.2; margin: .5rem 0 .6rem; }
.about p { font-size: .95rem; line-height: 1.55; }
.pipeline { background: #f8fafc; border: 1px solid var(--rule); border-radius: .75rem; display: block;
  height: auto; margin: 1rem 0; max-width: 100%; width: 100%; }
.about-links { display: flex; flex-wrap: wrap; gap: .35rem .5rem; margin: .5rem 0 0; }
.about-links a { border: 1px solid var(--rule); border-radius: 999px; font-size: .82rem; font-weight: 600;
  padding: .25rem .7rem; text-decoration: none; }
.about-links a:hover { border-color: var(--accent); }
.history-nav { margin-bottom: 1.25rem; }
.history-label { color: var(--muted); font-size: .72rem; font-weight: 650; letter-spacing: .08em;
  margin: 0 0 .4rem; text-transform: uppercase; }
.history-nav ul { display: flex; gap: .4rem; margin: 0; overflow-x: auto; padding-bottom: .2rem; }
.history-nav li a, .history-nav li strong { align-items: center; border: 1px solid var(--rule);
  border-radius: .55rem; display: flex; flex-direction: column; font-weight: 600; font-size: .82rem;
  line-height: 1.25; min-width: 3.6rem; padding: .35rem .55rem; text-decoration: none; }
.history-nav li a:hover { border-color: var(--accent); }
.history-nav time { display: contents; }
.weekday { color: var(--muted); font-size: .66rem; letter-spacing: .07em; text-transform: uppercase; }
.history-nav [aria-current] { background: var(--text); border-color: var(--text); color: var(--bg); }
.history-nav [aria-current] .weekday { color: inherit; opacity: .75; }
.muted { color: var(--muted); }
.briefing-content h1, .briefing-content h2, .briefing-content h3 { line-height: 1.2; }
.briefing-content h1 { font-family: var(--serif); font-size: clamp(2rem, 7vw, 2.85rem);
  letter-spacing: -.015em; margin: .15rem 0 .9rem; }
.briefing-content h1 + hr { border-top: 3px double var(--strong-rule); }
.briefing-content hr { border: 0; border-top: 1px solid var(--rule); margin: .9rem 0; }
.briefing-content ul { list-style: disc; padding-left: 1.25rem; }
.briefing-content li { margin: .35rem 0; }
.briefing-content pre { background: var(--chip-bg); border: 1px solid var(--rule); overflow-x: auto; padding: 1rem; }
.briefing-content code { background: var(--chip-bg); border-radius: .2rem; padding: .1rem .25rem; }
.briefing-content pre code { background: none; padding: 0; }
.briefing-content blockquote { border-left: .25rem solid var(--rule); margin-left: 0; padding-left: 1rem; }
.dateline { color: var(--muted); font-size: .75rem; font-weight: 650; letter-spacing: .09em;
  margin: 0; text-transform: uppercase; }
.status-chip { font-size: .88rem; }
.status-chip a { text-decoration: underline; }
p.status-chip { border-radius: .9rem; display: inline-block; font-weight: 600; margin: .1rem 0 .4rem;
  padding: .2rem .75rem; }
.status-ok { background: var(--ok-bg); color: var(--ok); }
.status-warn { background: var(--warn-bg); color: var(--warn); }
.status-bad { background: var(--bad-bg); color: var(--bad); }
.status-chip a:hover { color: inherit; }
.corpus-window { color: var(--muted); font-size: .88rem; margin: 0; }
.section-nav { background: var(--bg); border-bottom: 1px solid var(--rule); margin: 0 0 .5rem;
  position: sticky; top: 0; z-index: 1; }
.briefing-content .section-nav ul { display: flex; gap: .3rem 1.1rem; list-style: none; margin: 0;
  overflow-x: auto; padding: .6rem 0; white-space: nowrap; }
.briefing-content .section-nav li { margin: 0; }
.section-nav a { font-size: .88rem; font-weight: 600; text-decoration: none; }
.section-nav .count { color: var(--muted); font-size: .75rem; font-weight: 500; margin-left: .3rem; }
.topic, .run-notes { scroll-margin-top: 3.5rem; }
.topic > h2 { border-top: 2px solid var(--strong-rule); font-family: var(--serif);
  font-size: 1.75rem; margin: 2.25rem 0 .25rem; padding-top: .55rem; }
.group-label { color: var(--muted); font-size: .76rem; letter-spacing: .09em;
  margin: 1.4rem 0 .6rem; text-transform: uppercase; }
.briefing-content .story { background: var(--surface); border: 1px solid var(--rule);
  border-radius: .65rem; font-family: var(--serif); font-size: 1.05rem; line-height: 1.6;
  margin: 0 0 .9rem; padding: .95rem 1.15rem 1rem; }
.story-title { font-family: var(--sans); font-size: 1.06rem; line-height: 1.35; }
.story-dash { display: block; font-size: 0; height: .3rem; }
.story-tag { border: 1px solid var(--rule); border-radius: 999px; color: var(--muted);
  font-family: var(--sans); font-size: .66rem; font-weight: 600; letter-spacing: .06em;
  margin-left: .35rem; padding: .05rem .45rem; text-transform: uppercase; vertical-align: .18em;
  white-space: nowrap; }
.sources { display: flex; flex-wrap: wrap; gap: .35rem; margin-top: .65rem; }
.source-chip { background: var(--chip-bg); border-radius: 999px; color: var(--chip-text);
  font-family: var(--sans); font-size: .76rem; line-height: 1.5; max-width: 100%; overflow: hidden;
  padding: .12rem .62rem; text-decoration: none; text-overflow: ellipsis; white-space: nowrap; }
.source-chip:hover { background: var(--accent); color: var(--bg); }
.source-hn { background: var(--hn-bg); color: var(--hn); }
.run-notes { background: var(--surface); border: 1px solid var(--rule); border-radius: .75rem;
  font-size: .92rem; margin-top: 3rem; padding: .4rem 1.3rem 1rem; }
.run-notes > h2 { font-size: 1.2rem; margin: .9rem 0 .2rem; }
.run-notes h3 { color: var(--muted); font-size: .8rem; letter-spacing: .08em; margin-top: 1.6rem;
  text-transform: uppercase; }
.run-notes .sources, .excluded-topics .sources { margin-top: .35rem; }
.integrity-summary { border: 2px solid var(--rule); padding: .8rem 1rem; border-radius: .4rem; }
.integrity-summary p { margin: .35rem 0; }
.integrity-report { max-width: 52rem; }
.integrity-report .site-header { margin-bottom: .5rem; padding-bottom: .5rem; }
.integrity-report .site-header p { display: none; }
.integrity-report .site-links { margin-top: .3rem; }
.integrity-report h1 { font-size: 1.65rem; margin: .5rem 0; }
.integrity-report h2 { font-size: 1.25rem; margin: 2rem 0 .5rem; }
.decision { font-family: var(--serif); font-size: 1.2rem; line-height: 1.45; }
.decision-facts, .generation-facts { color: var(--muted); font-size: .9rem; }
.generation-summary { font-size: .88rem; margin: 0 0 .2rem; }
.flag-list li, .coverage-list li { border-bottom: 1px solid var(--rule); padding: .45rem 0; }
.flag-list a { text-decoration: none; }
.diff { border-left: .25rem solid var(--rule); padding-left: .8rem; }
.diff-label { color: var(--muted); font-size: .75rem; font-weight: 650; letter-spacing: .08em;
  margin-bottom: 0; text-transform: uppercase; }
.operator-records { border-top: 2px solid var(--strong-rule); margin-top: 2.5rem; }
.operator-records > details { border-bottom: 1px solid var(--rule); margin: 0; padding: .55rem 0; }
.operator-records > details > summary { font-weight: 650; }
.action-ledger li, .story-change { border-bottom: 1px solid var(--rule); padding: .8rem 0; }
.semantic-audit, .action-ledger, .corpus-health, .excluded-topics, .operator-records { overflow-wrap: anywhere; }
table { border-collapse: collapse; width: 100%; margin: 1rem 0; font-variant-numeric: tabular-nums; }
caption { text-align: left; font-weight: 700; padding-bottom: .4rem; }
th, td { text-align: left; vertical-align: top; border-bottom: 1px solid var(--rule); padding: .5rem .7rem; }
.table-scroll { overflow-x: auto; }
.table-scroll table { min-width: 45rem; }
details { margin: .7rem 0; } summary { cursor: pointer; }
ins { text-decoration: underline; background: #298a2930; } del { background: #bd393930; }
.metrics-scope { border-left: .25rem solid var(--rule); color: var(--muted); padding-left: .8rem; }
.metrics-stat { font-size: 1.1rem; }
.metrics-chart { display: block; height: auto; margin: .6rem 0 1rem; max-width: 100%; width: 100%; }
.metrics-chart text { fill: var(--text); font-family: var(--sans); font-size: 15px; }
.metrics-chart .chart-value { fill: var(--muted); }
.chart-bar { fill: var(--accent); } .chart-unknown { fill: var(--warn); }
.chart-bar.cost-generation { fill: var(--accent); } .chart-bar.cost-review { fill: var(--muted); }
.chart-bar.disposition-ready { fill: var(--ok); } .chart-bar.disposition-blocked { fill: var(--bad); }
.chart-bar.disposition-no-record { fill: var(--warn); }
.chart-axis, .chart-grid { stroke: var(--rule); } .chart-grid { stroke-dasharray: 4 4; }
.chart-line { fill: none; stroke: var(--accent); stroke-width: 2; } .chart-point { fill: var(--accent); }
@media (max-width: 40rem) { body { padding: 1rem .75rem 3rem; } th, td { padding: .4rem; }
  .integrity-summary { padding: .6rem; }
  .briefing-content .story { font-size: 1rem; padding: .8rem .85rem .85rem; }
  .run-notes { padding: .3rem .9rem .8rem; } }
""".strip()


@dataclass(frozen=True)
class BriefingEntry:
    day: date
    disposition: str
    findings_count: int
    findings: tuple[ReviewFinding, ...]
    degraded_sources: tuple[str, ...]
    markdown: str | None
    repair_actions: tuple[dict[str, str], ...] = ()
    generation_failures: tuple[GenerationFailure, ...] = ()
    advisory_findings: tuple[ReviewFinding, ...] = ()
    provenance: Provenance | None = None
    semantic_audit: dict[str, Any] | None = None
    integrity: dict[str, Any] | None = None

    @property
    def slug(self) -> str:
        return self.day.isoformat()


def _entry_from_sidecar(path: Path) -> BriefingEntry:
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    entry = _entry_from_payload(payload, source=f"sidecar {path}", expected_slug=path.stem)
    markdown_path = path.with_suffix(".md")
    if entry.disposition in PAGE_DISPOSITIONS and not markdown_path.is_file():
        raise ValueError(
            f"{entry.disposition} sidecar {path} requires matching Markdown {markdown_path.name}"
        )
    markdown_bytes = markdown_path.read_bytes() if entry.disposition in PAGE_DISPOSITIONS else None
    _verify_published_artifact(entry, markdown_bytes, source=f"sidecar {path}")
    markdown = markdown_bytes.decode("utf-8") if markdown_bytes is not None else None
    return BriefingEntry(
        day=entry.day,
        disposition=entry.disposition,
        findings_count=entry.findings_count,
        findings=entry.findings,
        degraded_sources=entry.degraded_sources,
        markdown=markdown,
        repair_actions=entry.repair_actions,
        generation_failures=entry.generation_failures,
        advisory_findings=entry.advisory_findings,
        provenance=entry.provenance,
        semantic_audit=entry.semantic_audit,
        integrity=entry.integrity,
    )


def _verify_published_artifact(entry: BriefingEntry, markdown: bytes | None, *, source: str) -> None:
    """Bind a new public report's published-artifact claim to its exact UTF-8 bytes."""
    if entry.integrity is None:
        return
    published = next((a for a in entry.integrity["artifacts"] if a["id"] == "published"), None)
    if published is not None and (
        markdown is None or hashlib.sha256(markdown).hexdigest() != published["sha256"]
    ):
        raise ValueError(f"{source} integrity published artifact does not match Markdown")


def _parse_finding_entries(
    raw_findings: list[object],
    *,
    label: str,
) -> list[ReviewFinding]:
    """Parse one finding-shaped list, shared by ``findings`` and ``advisory_findings``."""
    findings: list[ReviewFinding] = []
    for index, raw_finding in enumerate(raw_findings):
        finding = parse_finding(raw_finding, require_context=True)
        if finding is None:
            raise ValueError(
                f"{label} {index} must contain exactly {sorted(FINDING_V3_FIELDS)}: "
                "non-empty strings, level ERROR or WARN, and a context that is null "
                f"or contains exactly {sorted(CONTEXT_FIELDS)} as non-empty strings"
            )
        findings.append(finding)
    return findings


def _entry_from_payload(
    payload: object,
    *,
    source: str,
    expected_slug: str | None = None,
) -> BriefingEntry:
    if not isinstance(payload, dict) or set(payload) != SIDECAR_FIELDS:
        raise ValueError(f"{source} must contain exactly {sorted(SIDECAR_FIELDS)}")

    raw_date = payload["date"]
    disposition = payload["disposition"]
    findings_count = payload["findings_count"]
    raw_findings = payload["findings"]
    degraded_sources = payload["degraded_sources"]
    if not isinstance(raw_date, str):
        raise ValueError(f"{source} date must be an ISO date string")
    try:
        parsed_date = date.fromisoformat(raw_date)
    except ValueError as exc:
        raise ValueError(f"{source} date must be an ISO date string") from exc
    if raw_date != parsed_date.isoformat() or (
        expected_slug is not None and expected_slug != raw_date
    ):
        raise ValueError(f"{source} date must match its filename")
    if disposition not in DISPOSITIONS:
        raise ValueError(f"{source} has an invalid disposition")
    if (
        not isinstance(findings_count, int)
        or isinstance(findings_count, bool)
        or findings_count < 0
    ):
        raise ValueError(f"{source} findings_count must be a non-negative integer")
    if (
        not isinstance(degraded_sources, list)
        or any(not isinstance(source, str) or not source.strip() for source in degraded_sources)
        or len(set(degraded_sources)) != len(degraded_sources)
    ):
        raise ValueError(f"{source} degraded_sources must be unique non-empty strings")
    if not isinstance(raw_findings, list):
        raise ValueError(f"{source} findings must be an array")
    findings = _parse_finding_entries(
        raw_findings,
        label=f"{source} finding",
    )
    if disposition == "review_required" and len(findings) != findings_count:
        raise ValueError(f"{source} must include every review-required finding")
    if disposition != "review_required" and findings:
        raise ValueError(f"{source} findings details are allowed only for review_required entries")
    raw_advisory_findings = payload.get("advisory_findings", [])
    if not isinstance(raw_advisory_findings, list):
        raise ValueError(f"{source} advisory findings must be an array")
    advisory_findings = _parse_finding_entries(
        raw_advisory_findings,
        label=f"{source} advisory finding",
    )
    if advisory_findings and disposition not in PAGE_DISPOSITIONS:
        raise ValueError(f"{source} advisory findings require a published disposition")
    generation_failures = parse_generation_failures(payload.get("generation_failures", []))
    if generation_failures and disposition != "blocked":
        raise ValueError(f"{source} generation failures require a blocked disposition")
    repair_actions = parse_repair_actions(payload.get("repair_actions"))
    semantic_audit = parse_semantic_audit(payload.get("semantic_audit"))
    integrity = parse_integrity(payload.get("integrity"), semantic_audit=semantic_audit,
                                disposition=disposition)
    if semantic_audit is not None and disposition not in PAGE_DISPOSITIONS:
        raise ValueError(f"{source} semantic audit requires a public artifact")
    provenance = parse_provenance(payload.get("provenance"))
    if provenance is not None and disposition not in PAGE_DISPOSITIONS:
        raise ValueError(f"{source} provenance requires a public artifact")
    return BriefingEntry(
        day=parsed_date,
        disposition=disposition,
        findings_count=findings_count,
        findings=tuple(findings),
        degraded_sources=tuple(degraded_sources),
        markdown=None,
        repair_actions=repair_actions,
        generation_failures=generation_failures,
        advisory_findings=tuple(advisory_findings),
        provenance=provenance,
        semantic_audit=semantic_audit,
        integrity=integrity,
    )


def _load_history(path: Path) -> list[BriefingEntry]:
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "entries"}
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != HISTORY_SCHEMA_VERSION
        or not isinstance(payload.get("entries"), list)
    ):
        raise ValueError(f"history {path} must use schema_version {HISTORY_SCHEMA_VERSION} with an entries array")
    entries: list[BriefingEntry] = []
    seen: set[str] = set()
    for index, raw_entry in enumerate(payload["entries"]):
        entry = _entry_from_history_row(raw_entry, source=f"history {path} entry {index}")
        if entry.slug in seen:
            raise ValueError(f"history {path} contains duplicate date {entry.slug}")
        seen.add(entry.slug)
        entries.append(entry)
    return entries


def _entry_from_history_row(raw_entry: object, *, source: str) -> BriefingEntry:
    """Validate one history-shaped row: sidecar metadata plus its Markdown."""
    if not isinstance(raw_entry, dict) or set(raw_entry) != HISTORY_FIELDS:
        raise ValueError(f"{source} must contain exactly {sorted(HISTORY_FIELDS)}")
    metadata = {key: raw_entry[key] for key in SIDECAR_FIELDS if key in raw_entry}
    entry = _entry_from_payload(
        metadata,
        source=source,
    )
    markdown = raw_entry["markdown"]
    if (entry.disposition in PAGE_DISPOSITIONS and not isinstance(markdown, str)) or (
        entry.disposition not in PAGE_DISPOSITIONS and markdown is not None
    ):
        raise ValueError(f"{source} markdown does not match its disposition")
    _verify_published_artifact(
        entry, markdown.encode("utf-8") if markdown is not None else None, source=source,
    )
    return BriefingEntry(
        day=entry.day,
        disposition=entry.disposition,
        findings_count=entry.findings_count,
        findings=entry.findings,
        degraded_sources=entry.degraded_sources,
        markdown=markdown,
        repair_actions=entry.repair_actions,
        generation_failures=entry.generation_failures,
        advisory_findings=entry.advisory_findings,
        provenance=entry.provenance,
        semantic_audit=entry.semantic_audit,
        integrity=entry.integrity,
    )


def _finding_history_payload(finding: ReviewFinding) -> dict[str, object]:
    context = finding.context
    return {
        "level": finding.level,
        "check": finding.check,
        "domain": finding.domain,
        "message": finding.message,
        "context": (
            {
                "section": context.section,
                "headline": context.headline,
                "model_authored": context.model_authored,
                **({"path": context.path} if context.path is not None else {}),
            }
            if context is not None
            else None
        ),
    }


def _history_entry_payload(entry: BriefingEntry) -> dict[str, object]:
    return {
        "semantic_audit": entry.semantic_audit,
        "integrity": entry.integrity,
        "date": entry.slug,
        "disposition": entry.disposition,
        "findings_count": entry.findings_count,
        "findings": [_finding_history_payload(finding) for finding in entry.findings],
        "degraded_sources": list(entry.degraded_sources),
        "repair_actions": [dict(action) for action in entry.repair_actions],
        "generation_failures": [failure.payload() for failure in entry.generation_failures],
        "advisory_findings": [
            _finding_history_payload(finding) for finding in entry.advisory_findings
        ],
        "provenance": (
            provenance_payload(entry.provenance) if entry.provenance is not None else None
        ),
        "markdown": entry.markdown,
    }


def _history_payload(entries: list[BriefingEntry]) -> dict[str, object]:
    return {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "entries": [_history_entry_payload(entry) for entry in entries],
    }


def _day_record_payload(entry: BriefingEntry) -> dict[str, object]:
    """One date's history entry under its own schema version."""
    return {"schema_version": DAY_RECORD_SCHEMA_VERSION, **_history_entry_payload(entry)}


def parse_day_record(payload: object, *, source: str) -> BriefingEntry:
    """Accept only the current per-day record shape; refuse every other one."""
    if (
        not isinstance(payload, dict)
        or set(payload) != HISTORY_FIELDS | {"schema_version"}
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != DAY_RECORD_SCHEMA_VERSION
    ):
        raise ValueError(
            f"{source} must use schema_version {DAY_RECORD_SCHEMA_VERSION} "
            f"with exactly {sorted(HISTORY_FIELDS)}"
        )
    row = {key: value for key, value in payload.items() if key != "schema_version"}
    return _entry_from_history_row(row, source=source)


def _metrics_row(entry: BriefingEntry) -> dict[str, Any]:
    return site_metrics.metrics_row(
        day=entry.day,
        disposition=entry.disposition,
        provenance=entry.provenance,
        semantic_audit=entry.semantic_audit,
        integrity=entry.integrity,
        generation_failures=len(entry.generation_failures),
        findings_count=entry.findings_count,
        advisory_findings=len(entry.advisory_findings),
    )


def _document(
    title: str,
    body: str,
    *,
    asset_prefix: str = "",
    about_href: str = "index.html#how-it-works",
) -> str:
    escaped_title = html.escape(title)
    escaped_description = html.escape(PROJECT_DESCRIPTION)
    escaped_asset_prefix = html.escape(asset_prefix, quote=True)
    escaped_about_href = html.escape(about_href, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        # Pages link out to dozens of news hosts; never send them the page URL.
        '<meta name="referrer" content="no-referrer">\n'
        f'<meta name="description" content="{escaped_description}">\n'
        f'<meta property="og:title" content="{escaped_title}">\n'
        f'<meta property="og:description" content="{escaped_description}">\n'
        '<meta property="og:type" content="website">\n'
        f'<meta property="og:image" content="{SITE_URL}og-card.png">\n'
        '<meta property="og:image:width" content="1200">\n'
        '<meta property="og:image:height" content="630">\n'
        '<meta name="twitter:card" content="summary_large_image">\n'
        f'<link rel="icon" href="{escaped_asset_prefix}favicon-light.png" '
        'type="image/png" sizes="192x192">\n'
        f'<link rel="icon" href="{escaped_asset_prefix}favicon-light.png" '
        'type="image/png" sizes="192x192" media="(prefers-color-scheme: light)">\n'
        f'<link rel="icon" href="{escaped_asset_prefix}favicon-dark.png" '
        'type="image/png" sizes="192x192" media="(prefers-color-scheme: dark)">\n'
        f'<link rel="apple-touch-icon" href="{escaped_asset_prefix}favicon-light.png">\n'
        f"<title>{escaped_title}</title>\n<style>{STYLE}</style>\n"
        "</head>\n"
        + ('<body class="integrity-report">\n' if title.startswith("Integrity report") else "<body>\n")
        +
        '<header class="site-header">'
        f'<a class="site-name" href="{escaped_asset_prefix}index.html">news-briefing</a>'
        f"<p>{escaped_description}</p>"
        '<nav class="site-links" aria-label="Project">'
        f'<a href="{escaped_about_href}">How it works</a>'
        f'<a href="{escaped_asset_prefix}metrics.html">Metrics</a>'
        f'<a href="{PROJECT_URL}">Source</a>'
        "</nav></header>\n"
        f"{body}\n"
        '<footer class="site-footer">Generated by '
        f'<a href="{PROJECT_URL}">news-briefing</a>. '
        f'<a href="{escaped_asset_prefix}metrics.html">Operational metrics</a> summarize the '
        "daily integrity records. "
        "Deterministic checks cover corpus and citation contracts. When available, semantic review "
        "assesses frozen excerpts; its judgments do not prove correctness.</footer>\n"
        "</body>\n</html>\n"
    )


# Reader-facing wording. The status chip, the briefing page's "Behind this
# briefing" panel, and the integrity report all describe source coverage with
# these labels, so the three surfaces cannot disagree. The operator wording in
# publication_schema.INTEGRITY_REASON_MESSAGES stays unchanged for history JSON.
_COVERAGE_LABELS = {
    "healthy": "All sources healthy",
    "empty": "Some sources returned nothing usable",
    "partial": "Some sources dropped undated items",
    "failed": "Some sources failed",
    "unknown": "Some sources had problems",
    "unrecorded": "Source health was not recorded",
}
_COVERAGE_RANK = {"healthy": 0, "partial": 1, "empty": 2, "failed": 3}
_SOURCE_HEALTH_UNAVAILABLE = ("source health unavailable",)
_HEALTH_REASON_PHRASES = {
    "fetch_error": "could not be fetched",
    "empty_source": "returned no items",
    "no_dated_entries": "returned items, none with a usable date",
    "no_window_entries": "had nothing new in this day's window",
    "entries_filtered": "had every item filtered out",
    "undated_entries": "dropped some items that had no date",
}
_HEALTH_STATUS_PHRASES = {
    "error": "could not be fetched",
    "empty": "returned no items",
    "quiet": "had nothing new in this day's window",
}
_SOURCE_KIND_LABELS = {"rss": "RSS feed", "hacker_news": "Hacker News search", "reddit": "subreddit"}
# Short clauses that complete "because …" in the report's decision sentence.
READER_REASON_PHRASES = {
    "incomplete_review": "the review did not finish",
    "unknown_billing": "the cost of some review calls was not reported",
    "target_limit": "too many stories needed repair",
    "all_sources_removed": "it would have removed every source from a story",
    "invalid_candidate": "the repaired version failed validation",
    "provider_failure": "the repair model call failed",
    "incomplete_followup": "the second review did not finish",
    "followup_flag": "a repaired story was flagged again",
    "no_targets": "no story needed repair",
    "confirmed_irrelevance": "a second check confirmed an off-topic source",
    "grouping_subset": "the repair kept a smaller set of sources",
    "audit_unavailable": "review records were unavailable",
    "verification_failed": "review records could not be verified",
    "baseline_unavailable": "the first draft was not recorded",
    "superseded_correction": "a later correction replaced this one",
    "deterministic_correction": "code-run checks required a correction",
    "preserved_selection": "code kept the selected sources",
    "promoted": "code promoted a selected story",
    "review_required": "the checker found problems that need a person to review them",
    "rejected": "the checker rejected the briefing",
    "no_result": "no model produced a briefing that passed the checks",
}
_UNPUBLISHED_PHRASES = {
    "blocked": "the run stopped before a briefing passed the publication checks",
    "rejected": READER_REASON_PHRASES["rejected"],
    "no_result": READER_REASON_PHRASES["no_result"],
    "degraded": "the run did not produce a publishable briefing",
}
_NUMBER_WORDS = ("no","one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


def _number_word(n: int) -> str:
    return _NUMBER_WORDS[n] if 0 <= n < len(_NUMBER_WORDS) else str(n)


@dataclass(frozen=True)
class SourceCoverage:
    """One account of source health shared by the chip, the panel, and the report."""

    state: str
    rows: tuple[tuple[str, str, str], ...] = ()  # (source name, source kind, reason)
    verified: bool = False  # rows come from the bound per-source health record
    quiet_rule: bool = False  # some rows are quiet sources listed under the category rule

    @property
    def label(self) -> str:
        return _COVERAGE_LABELS[self.state]


def _source_name(source_type: str, source_id: str) -> tuple[str, str]:
    """Return a source's display name and kind, e.g. ("r/ClaudeAI", "subreddit")."""
    name = {"hacker_news": f"“{source_id}”", "reddit": f"r/{source_id}"}.get(source_type, source_id)
    return name, _SOURCE_KIND_LABELS.get(source_type, source_type)


def _source_coverage(entry: BriefingEntry) -> SourceCoverage:
    health = entry.integrity["corpus_health"] if entry.integrity is not None else None
    if health is not None:
        rows, state, quiet = [], "healthy", False
        for row in degraded_health_records(health):
            reason = _HEALTH_REASON_PHRASES.get(row["reason"]) or _HEALTH_STATUS_PHRASES.get(
                row["status"], "had a problem")
            rows.append((*_source_name(row["source_type"], row["source_id"]), reason))
            # A source still "ok" returned usable dated items and only dropped
            # undated ones; it lowers coverage without returning nothing.
            row_state = {"error": "failed", "ok": "partial"}.get(row["status"], "empty")
            if _COVERAGE_RANK[row_state] > _COVERAGE_RANK[state]:
                state = row_state
            quiet = quiet or row["status"] == "quiet"
        return SourceCoverage(state, tuple(rows), verified=True, quiet_rule=quiet)
    if entry.degraded_sources == _SOURCE_HEALTH_UNAVAILABLE:
        return SourceCoverage("unrecorded")
    if entry.degraded_sources:
        rows = []
        for label in entry.degraded_sources:
            source_type, separator, source_id = label.partition(":")
            if not separator:
                source_type, source_id = "", label
            rows.append((*_source_name(source_type, source_id), "reason not recorded"))
        return SourceCoverage("unknown", tuple(rows))
    return SourceCoverage("healthy")


def _coverage_html(coverage: SourceCoverage) -> str:
    """Render the coverage state and the affected sources, escaped."""
    parts = [f'<p class="coverage-state coverage-{coverage.state}">{html.escape(coverage.label)}.</p>']
    if coverage.rows:
        items = "".join(
            f"<li><strong>{html.escape(name)}</strong>"
            + (f" ({html.escape(kind)})" if kind else "")
            + f" {html.escape(reason)}</li>"
            for name, kind, reason in coverage.rows
        )
        parts.append(f'<ul class="coverage-list">{items}</ul>')
    if coverage.quiet_rule:
        limit = corpus_schema.QUIET_SOURCE_DEGRADED_THRESHOLD
        parts.append(
            '<p class="muted">A slow source with nothing new is normal. When more than '
            f"{_number_word(limit)} sources in one category have nothing new on the same day, "
            "all of them are listed because that category’s coverage is reduced.</p>"
        )
    return "".join(parts)


_CORPUS_HEALTH_HEADING = "### Corpus health"
_CORPUS_HEALTH_EXPLANATIONS = {
    "Coverage was degraded by the source failures or empty responses listed below.",
    "Coverage was degraded by the source failures, empty responses, or undated drops listed below.",
}
_TYPE_LABELS = {
    "rss": ("RSS feed", "RSS feeds"),
    "hacker_news": ("Hacker News search", "Hacker News searches"),
    "reddit": ("subreddit", "subreddits"),
}
_STATUS_SENTENCES = {
    "empty": "returned no items in this day's window",
    "error": "fetch failed",
}
_STATUS_BULLET_LABELS = {
    "empty": "no items in this day's window",
    "error": "fetch failed",
}


def _corpus_health_records(
    fence_body: str,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, int]]] | None:
    """Strictly parse the machine block; ``None`` on any shape mismatch."""
    try:
        payload = json.loads(fence_body)
    except ValueError:
        return None
    if (not isinstance(payload, dict)
            or set(payload) not in ({"failed_sources"}, {"failed_sources", "undated_sources"})):
        return None
    sources = payload["failed_sources"]
    if not isinstance(sources, list):
        return None
    keys = ("source_type", "source_id", "status")
    failures: list[tuple[str, str, str]] = []
    for item in sources:
        if not isinstance(item, dict) or set(item) != set(keys):
            return None
        for key in keys:
            value = item[key]
            if not isinstance(value, str) or not value:
                return None
            # JSON \n/\r/\t escapes fit in a single-line fence; splicing them
            # into the page would promote fenced text to active Markdown
            # (injected headings, story anchors, fence desyncs). Anything
            # unrenderable stays fenced.
            if any(char < " " or char == "\x7f" for char in value):
                return None
        failures.append((item["source_type"], item["source_id"], item["status"]))
    undated: list[tuple[str, str, int]] = []
    undated_value = payload.get("undated_sources", [])
    if not isinstance(undated_value, list):
        return None
    seen_undated: set[tuple[str, str]] = set()
    for item in undated_value:
        if (not isinstance(item, dict)
                or set(item) != {"source_type", "source_id", "count"}
                or not isinstance(item.get("source_type"), str)
                or not item["source_type"]
                or not isinstance(item.get("source_id"), str)
                or not item["source_id"]
                or not isinstance(item.get("count"), int)
                or isinstance(item.get("count"), bool)
                or item["count"] <= 0):
            return None
        if any(any(char < " " or char == "\x7f" for char in item[key])
               for key in ("source_type", "source_id")):
            return None
        identity = (item["source_type"], item["source_id"])
        if identity in seen_undated:
            return None
        seen_undated.add(identity)
        undated.append((item["source_type"], item["source_id"], item["count"]))
    if not failures and not undated:
        return None
    return failures, undated


def _join_phrases(phrases: list[str]) -> str:
    if len(phrases) == 1:
        return phrases[0]
    if len(phrases) == 2:
        return f"{phrases[0]} and {phrases[1]}"
    return ", ".join(phrases[:-1]) + f", and {phrases[-1]}"


def _corpus_health_prose(failures: list[tuple[str, str, str]],
                         undated: list[tuple[str, str, int]]) -> list[str]:
    """Grouped Markdown prose for the failure list, in first-appearance order."""
    groups: dict[tuple[str, str], list[str]] = {}
    for source_type, source_id, status in failures:
        groups.setdefault((source_type, status), []).append(source_id)

    def count_phrase(source_type: str, count: int) -> str:
        singular, plural = _TYPE_LABELS.get(source_type, (source_type, source_type))
        return f"{count} {singular if count == 1 else plural}"

    sentences: list[str] = []
    ordered_statuses = list(dict.fromkeys(status for _, status in groups))
    if "empty" in ordered_statuses:
        ordered_statuses.remove("empty")
        ordered_statuses.insert(0, "empty")
    for status in ordered_statuses:
        phrases = [
            count_phrase(source_type, len(ids))
            for (source_type, group_status), ids in groups.items()
            if group_status == status
        ]
        verb = _STATUS_SENTENCES.get(status, status)
        sentences.append(f"{_join_phrases(phrases)} {verb}.")
    if undated:
        item_count = sum(count for _source_type, _source_id, count in undated)
        source_count = len(undated)
        sentences.append(
            f"{source_count} source{'s' if source_count != 1 else ''} dropped "
            f"{item_count} item{'s' if item_count != 1 else ''} without parseable dates.")

    lines = [f"⚠ {' '.join(sentences)}", ""]
    for (source_type, status), ids in groups.items():
        _, plural = _TYPE_LABELS.get(source_type, (source_type, source_type))
        label = plural[0].upper() + plural[1:]
        bullet_status = _STATUS_BULLET_LABELS.get(status, status)
        rendered_ids = ", ".join(
            f'"{source_id}"' if source_type == "hacker_news" else source_id
            for source_id in ids
        )
        lines.append(f"- **{label} — {bullet_status}:** {rendered_ids}")
    for source_type, source_id, count in undated:
        singular, _plural = _TYPE_LABELS.get(source_type, (source_type, source_type))
        rendered_id = f'"{source_id}"' if source_type == "hacker_news" else source_id
        lines.append(
            f"- **{singular[0].upper() + singular[1:]} — undated items dropped:** "
            f"{rendered_id} ({count})")
    return lines


def _humanize_corpus_health(markdown: str) -> str:
    """Replace the machine-readable corpus health block with grouped prose.

    Page rendering only — history.json keeps the raw machine block. The parse
    is strict and fail-closed: any deviation from the exact renderer-emitted
    shape (heading, fixed explanation line, blank line, single-line ```json
    fence) leaves the markdown untouched, so unexpected content is escaped by
    the Markdown parser rather than interpreted.
    """
    lines = markdown.split("\n")
    # Approximate (CommonMark-lite) fence tracking — any ```-prefixed line
    # toggles; every divergence fails safe (the block stays verbatim).
    in_fence = False
    for index, line in enumerate(lines):
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or line != _CORPUS_HEALTH_HEADING:
            continue
        block = lines[index + 1 : index + 6]
        if len(block) < 5 or block[4] != "```":
            return markdown
        if block[0] not in _CORPUS_HEALTH_EXPLANATIONS or block[1:3] != ["", "```json"]:
            return markdown
        records = _corpus_health_records(block[3])
        if records is None:
            return markdown
        prose = _corpus_health_prose(*records)
        return "\n".join(lines[: index + 1] + [""] + prose + lines[index + 6 :])
    return markdown


def _markdown_structure_mask(lines: list[str]) -> list[bool]:
    """Identify lines that can safely act as Markdown structure."""
    outside: list[bool] = []
    fence_char: str | None = None
    fence_length = 0
    fence = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
    for line in lines:
        match = fence.match(line)
        if fence_char is None:
            outside.append(True)
            if match is not None:
                marker, info = match.groups()
                if marker[0] != "`" or "`" not in info:
                    fence_char = marker[0]
                    fence_length = len(marker)
            continue
        outside.append(False)
        if (
            match is not None
            and match.group(1)[0] == fence_char
            and len(match.group(1)) >= fence_length
            and not match.group(2).strip()
        ):
            fence_char = None
            fence_length = 0
    return outside


# Excerpt-bounded quality heuristics stay in run artifacts and manifests; the
# reader page omits their rows from the Run outcome warning list.
_REPORT_ONLY_QUALITY_CHECKS = frozenset(QUALITY_CHECKS - ADVISORY_QUALITY_CHECKS)
_RUN_OUTCOME_HEADING = "### Run outcome"
_WARNING_ROW = re.compile(r"^- WARN \[[a-z_]+/([a-z_]+)\] — ")


def _omit_report_only_warnings(markdown: str) -> str:
    """Drop report-only heuristic rows from the Run outcome warning list.

    A list left empty reads "None", matching the renderer's empty-list form.
    """
    lines = markdown.split("\n")
    structural = _markdown_structure_mask(lines)
    output: list[str] = []
    in_run_outcome = False
    warnings_start: int | None = None
    dropped = False

    def close_warnings() -> None:
        nonlocal warnings_start, dropped
        if warnings_start is not None and dropped and not any(
            line.startswith("- ") for line in output[warnings_start:]
        ):
            output.insert(warnings_start, "None")
        warnings_start = None
        dropped = False

    for index, line in enumerate(lines):
        if structural[index] and (line.startswith("### ") or (in_run_outcome and line.startswith("**"))):
            close_warnings()
            if line.startswith("### "):
                in_run_outcome = line == _RUN_OUTCOME_HEADING
            elif line == "**Warnings**":
                warnings_start = len(output) + 1
        elif warnings_start is not None and structural[index]:
            match = _WARNING_ROW.match(line)
            if match is not None and match.group(1) in _REPORT_ONLY_QUALITY_CHECKS:
                dropped = True
                continue
        output.append(line)
    close_warnings()
    return "\n".join(output)


_COVERAGE_ROW = re.compile(r"^- Coverage: `[a-z_]+`$")
# Reader wording for the Run outcome footer. The producer writes machine axes
# (agent_runner.outcomes.classify_outcome); the page shows them as sentences.
# A known disposition always becomes its lead sentence. An axis value outside
# these maps keeps the four axis rows as recorded, so a new or unexpected
# outcome is shown rather than hidden; a disposition outside the map keeps
# its line too.
_OUTCOME_DISPOSITION_LINE = re.compile(r"^\*\*Disposition: ([A-Z ]+)\*\*$")
_OUTCOME_AXIS_ROW = re.compile(r"^- (Protocol|Contract|Evidence): `([a-z_]+)`$")
_OUTCOME_COVERAGE_ROW = re.compile(r"^- Coverage: (?:`([a-z_]+)`|([^`]+))$")
_OUTCOME_DISPOSITIONS = {
    "READY": "Passed generation checks.",
    "REVIEW REQUIRED": "Withheld for review after generation checks.",
    "REJECTED": "Rejected by generation checks.",
    "NO RESULT": "Generation produced no result.",
}
_OUTCOME_AXES = {
    "Protocol": {
        "completed": "the generation protocol completed",
        "no_result": "the generation protocol did not complete",
    },
    "Contract": {
        "accepted": "the output contract was accepted",
        "review_required": "the output contract needs review",
        "rejected": "the output contract was rejected",
        "not_evaluated": "the output contract was not evaluated",
    },
    "Evidence": {
        "corpus_bound": "every citation resolved inside the frozen corpus",
        "violated": "a citation pointed outside the frozen corpus",
        "review_required": "the evidence support needs review",
        "unassessed": "the evidence support was not assessed",
    },
}
_OUTCOME_COVERAGE = {"full": "Every source was fetched.", "degraded": "Source coverage was degraded."}
_EMPTY_FINDING_GROUPS = {"**Errors**": "No checker errors.", "**Warnings**": "No checker warnings."}


def _outcome_axes_sentence(lines: list[str], structural: list[bool], start: int) -> tuple[str, int] | None:
    """Fold the blank line and four axis rows after a disposition line into prose.

    Returns the sentence and the number of lines consumed, or None when the
    rows are not exactly the producer's shape with known values.
    """
    rows = lines[start:start + 5]
    if len(rows) != 5 or rows[0] != "" or not all(structural[start:start + 5]):
        return None
    phrases: dict[str, str] = {}
    coverage: str | None = None
    for row in rows[1:]:
        axis = _OUTCOME_AXIS_ROW.match(row)
        if axis is not None:
            phrase = _OUTCOME_AXES[axis.group(1)].get(axis.group(2))
            if phrase is None:
                return None
            phrases[axis.group(1)] = phrase
            continue
        coverage_row = _OUTCOME_COVERAGE_ROW.match(row)
        if coverage_row is None:
            return None
        code, label = coverage_row.groups()
        coverage = _OUTCOME_COVERAGE.get(code) if code is not None else f"{label.strip()}."
        if coverage is None:
            return None
    if set(phrases) != set(_OUTCOME_AXES) or coverage is None:
        return None
    protocol = phrases["Protocol"]
    sentence = (
        f"{protocol[0].upper()}{protocol[1:]}, {phrases['Contract']}, "
        f"and {phrases['Evidence']}. {coverage}"
    )
    return sentence, 5


def _humanize_run_outcome(markdown: str) -> str:
    """Rewrite the Run outcome footer's machine axes as reader sentences.

    Page rendering only; history.json keeps the code-owned footer verbatim.
    The disposition line becomes a lead sentence, its four axis rows fold into
    the same paragraph, and an empty Errors or Warnings list becomes one
    sentence. Only structural lines are matched, so fenced or model text is
    untouched. An unknown axis value keeps the axis rows as written under the
    rewritten lead; an unknown disposition keeps its own line as written.
    """
    lines = markdown.split("\n")
    structural = _markdown_structure_mask(lines)
    output: list[str] = []
    in_run_outcome = False
    index = 0
    while index < len(lines):
        line = lines[index]
        if structural[index] and line.startswith("### "):
            in_run_outcome = line == _RUN_OUTCOME_HEADING
        elif in_run_outcome and structural[index]:
            disposition = _OUTCOME_DISPOSITION_LINE.match(line)
            lead = _OUTCOME_DISPOSITIONS.get(disposition.group(1)) if disposition else None
            if lead is not None:
                folded = _outcome_axes_sentence(lines, structural, index + 1)
                if folded is None:
                    output.append(f"**{lead}**")
                    index += 1
                else:
                    output.append(f"**{lead}** {folded[0]}")
                    index += 1 + folded[1]
                continue
            if (
                line in _EMPTY_FINDING_GROUPS
                and index + 1 < len(lines)
                and structural[index + 1]
                and lines[index + 1] == "None"
            ):
                output.append(_EMPTY_FINDING_GROUPS[line])
                index += 2
                continue
        output.append(line)
        index += 1
    return "\n".join(output)
_SOURCE_NOTE_GROUPS = frozenset({"**Source issues**", "**Undated source drops**"})


def _merge_source_notes(markdown: str, coverage: SourceCoverage) -> str:
    """Describe coverage in the footer with the page's shared source wording.

    Page rendering only; history.json keeps the code-owned footer verbatim.
    The Run outcome coverage axis becomes the shared coverage label. When the
    verified per-source record supplies every affected source and reason, the
    footer's Corpus health section and its fetch-failure and undated-drop
    lists are dropped because the panel's Sources list already states them.
    Only structural lines are matched, so fenced or model text is untouched.
    """
    lines = markdown.split("\n")
    structural = _markdown_structure_mask(lines)
    output: list[str] = []
    section: str | None = None
    dropping = False
    for index, line in enumerate(lines):
        if structural[index] and line.startswith("### "):
            section = line
            dropping = coverage.verified and line == _CORPUS_HEALTH_HEADING
        elif structural[index] and section == _RUN_OUTCOME_HEADING and line.startswith("**"):
            dropping = coverage.verified and line in _SOURCE_NOTE_GROUPS
        if dropping:
            continue
        if structural[index] and section == _RUN_OUTCOME_HEADING and _COVERAGE_ROW.match(line):
            line = f"- Coverage: {coverage.label}"
        output.append(line)
    return "\n".join(output)


def _autolink_citation(match: re.Match[str]) -> str:
    """Wrap one 🔗 citation URL, keeping sentence punctuation out of the href.

    The checker grounds citation URLs after stripping trailing punctuation
    (eval_briefing._clean_link_url), so the href must stop at the same
    boundary or a grounded "🔗 url." would link to a dead destination.
    """
    url = match.group(2)
    cleaned = eval_briefing._clean_link_url(url)
    return f"{match.group(1)}<{cleaned}>{url[len(cleaned):]}"


def _is_web_link(url: str) -> bool:
    """Restrict rendered links to the http(s) forms the checker detects.

    Commonmark autolinks accept any scheme (<ftp://…>, <mailto:…>) and
    markdown-it's default validateLink blocks only a small script blocklist;
    eval_briefing's destination grammar detects http(s), protocol-relative,
    and www. spellings, so everything else must render inert to keep the
    renderer and the checker in lockstep.
    """
    return url.lower().startswith(("http://", "https://"))


def _render_markdown(markdown: str, coverage: SourceCoverage | None = None) -> str:
    """Render untrusted Markdown with only code-owned citation links live."""
    markdown_it = importlib.import_module("markdown_it")
    # linkify is deliberately OFF: it would turn any bare domain a model wrote
    # into prose (e.g. "attacker.com") into a live link the corpus never
    # grounded. Only the code-owned citation URLs become links, by wrapping
    # each "🔗 …" destination in a commonmark autolink below; arbitrary prose
    # renders inert, and validateLink refuses the non-http(s) schemes the
    # checker's destination grammar does not detect.
    # The link, image, and reference rules are disabled too: model Markdown
    # links are a second grammar (CommonMark resolves backslash escapes and
    # entities inside destinations) that the checker would have to mirror
    # exactly. Only the code-owned autolinks above may produce an <a>.
    parser = markdown_it.MarkdownIt("commonmark", {"html": False})
    parser.disable(["link", "image", "reference"])
    parser.validateLink = _is_web_link
    public_markdown = markdown or ""
    public_markdown = _omit_report_only_warnings(public_markdown)
    if coverage is not None:
        public_markdown = _merge_source_notes(public_markdown, coverage)
    public_markdown = _humanize_corpus_health(public_markdown)
    public_markdown = _humanize_run_outcome(public_markdown)
    public_markdown = _CITATION_AUTOLINK.sub(_autolink_citation, public_markdown)
    # With html disabled, story anchor comments would otherwise render as text.
    lines = [
        line for line in public_markdown.splitlines() if STORY_ANCHOR.match(line) is None
    ]
    return str(parser.render("\n".join(lines)))


# Page decoration below runs on markdown-it output, after untrusted text has
# been escaped and only code-owned citation autolinks are live. Each pattern
# matches the exact shape the renderer emits; anything else is left as plain
# rendered Markdown, so a mismatch costs styling, never content or links.
_CITATION_ANCHOR = re.compile(r'🔗\s*(HN:\s*)?<a href="([^"<>]*)">[^<]*</a>')
_CITATION_RUN = re.compile(r'(?:🔗\s*(?:HN:\s*)?<a href="[^"<>]*">[^<]*</a>\s*)+')
_STORY_OPENING = re.compile(
    r"<p><strong>([^<]*)</strong>(?: <em>\(([^<()]*)\)</em>)?((?: \[[^\]<]*\])*) — "
)
_STORY_LITERAL_TAG = re.compile(r" \[([^\]<]*)\]")
_GROUP_LABEL = re.compile(r"<p><strong>([^<]*)</strong></p>")
_SLOT_COUNT = re.compile(r" \(\d+ slots?\)$")
_TOPIC_HEADING = re.compile(r"<h2>([^<]*)</h2>")
_RUN_NOTES_START = re.compile(
    r"(?:<hr ?/?>\s*)?<h3>(?:Excluded Topics|Corpus health|Run outcome)\b"
)
_EXCLUDED_TOPICS_START = re.compile(r"(?:<hr ?/?>\s*)?<h3>Excluded Topics\b")
_RUN_NOTE_HEADING = re.compile(r"(?:<hr ?/?>\s*)?<h3>")
_LEADING_RULE = re.compile(r"^<hr ?/?>\s*")
_CORPUS_WINDOW = re.compile(r"<p>Corpus window: (\S+) → (\S+)</p>")
_SOURCE_HINT_LIMIT = 32
# Fixed English names: strftime's %a/%b/%A follow LC_TIME, and pages declare lang="en".
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _source_parts(href: str) -> tuple[str, str]:
    """Return the display host and last path segment of an escaped href."""
    try:
        parts = urlsplit(html.unescape(href))
        host = parts.hostname or ""
    except ValueError:
        return "", ""
    segments = [segment for segment in parts.path.split("/") if segment]
    hint = unquote(segments[-1]) if segments else ""
    hint = re.sub(r"\.(?:s?html?|php|aspx?)$", "", hint)
    hint = "".join(char for char in hint if char.isprintable())
    if len(hint) > _SOURCE_HINT_LIMIT:
        hint = hint[: _SOURCE_HINT_LIMIT - 1] + "…"
    return host.removeprefix("www."), hint


def _source_chips(run: re.Match[str]) -> str:
    """Replace one run of 🔗 citation links with labelled source chips.

    The href is markdown-it's escaped attribute value, reused unchanged; only
    the visible text changes from the full URL to its host. Hosts cited more
    than once in the same run also show their last path segment so readers can
    tell the links apart.
    """
    citations = [
        (match.group(1) is not None, match.group(2), *_source_parts(match.group(2)))
        for match in _CITATION_ANCHOR.finditer(run.group(0))
    ]
    article_hosts = [host for is_hn, _, host, _ in citations if not is_hn]
    chips = []
    for is_hn, href, host, hint in citations:
        if is_hn:
            label, css = "HN discussion", "source-chip source-hn"
        else:
            label, css = host or "source", "source-chip"
            if host and hint and article_hosts.count(host) > 1:
                label = f"{host} · {hint}"
        chips.append(f'<a class="{css}" href="{href}" title="{href}">{html.escape(label)}</a>')
    return f'<span class="sources">{"".join(chips)}</span>'


def _story_opening(match: re.Match[str]) -> str:
    tags = [match.group(2)] if match.group(2) else []
    tags += _STORY_LITERAL_TAG.findall(match.group(3))
    rendered_tags = "".join(f' <span class="story-tag">{tag}</span>' for tag in tags)
    return (
        f'<p class="story"><strong class="story-title">{match.group(1)}</strong>'
        f'{rendered_tags}<span class="story-dash"> — </span>'
    )


def _group_label(match: re.Match[str]) -> str:
    return f'<p class="group-label"><strong>{_SLOT_COUNT.sub("", match.group(1))}</strong></p>'


def _clock_label(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    meridiem = "AM" if moment.hour < 12 else "PM"
    return f"{_MONTHS[moment.month - 1]} {moment.day}, {hour}:{moment.minute:02d} {meridiem}"


def _corpus_window(match: re.Match[str]) -> str:
    try:
        start = datetime.fromisoformat(html.unescape(match.group(1)))
        end = datetime.fromisoformat(html.unescape(match.group(2)))
    except ValueError:
        return match.group(0)
    if start.tzinfo is None or end.tzinfo is None:
        return match.group(0)
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    return (
        '<p class="corpus-window">Covers news from '
        f'<time datetime="{match.group(1)}">{_clock_label(start)}</time> to '
        f'<time datetime="{match.group(2)}">{_clock_label(end)}</time> UTC</p>'
    )


def _anchor_id(label: str, used: set[str]) -> str:
    base = "topic-" + (re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "section")
    anchor, suffix = base, 2
    while anchor in used:
        anchor, suffix = f"{base}-{suffix}", suffix + 1
    used.add(anchor)
    return anchor


def _split_excluded_topics(notes: str) -> tuple[str, str]:
    """Separate the exclusion log from the other rendered run notes.

    The log runs from its heading to the next run-note heading. The integrity
    report shows it; the briefing page keeps the remaining notes.
    """
    start = _EXCLUDED_TOPICS_START.search(notes)
    if start is None:
        return notes, ""
    end = _RUN_NOTE_HEADING.search(notes, start.end())
    stop = end.start() if end is not None else len(notes)
    excluded = _LEADING_RULE.sub("", notes[start.start():stop], count=1)
    return notes[: start.start()] + notes[stop:], excluded


def _decorate_briefing(rendered: str, entry: BriefingEntry) -> str:
    """Add story cards, source chips, a section bar, and a run-notes panel."""
    rendered = _CITATION_RUN.sub(_source_chips, rendered)
    rendered = _CORPUS_WINDOW.sub(_corpus_window, rendered, count=1)
    notes_start = _RUN_NOTES_START.search(rendered)
    news = rendered[: notes_start.start()] if notes_start else rendered
    notes, excluded = _split_excluded_topics(rendered[notes_start.start():] if notes_start else "")
    news = _STORY_OPENING.sub(_story_opening, news)
    news = _GROUP_LABEL.sub(_group_label, news)

    pieces = re.split(r"(?=<h2>)", news)
    masthead, sections, nav_links = pieces[0], [], []
    used: set[str] = set()
    for piece in pieces[1:]:
        heading = _TOPIC_HEADING.match(piece)
        if heading is None:
            sections.append(piece)
            continue
        anchor = _anchor_id(html.unescape(heading.group(1)), used)
        count = piece.count('<p class="story">')
        nav_links.append(
            f'<li><a href="#{anchor}">{heading.group(1)}'
            f'<span class="count">{count}</span></a></li>'
        )
        sections.append(f'<section class="topic" id="{anchor}">{piece}</section>\n')
    if excluded:
        notes += (
            '<p class="muted">Stories considered and left out are listed in the '
            f'<a href="reports/{html.escape(entry.slug)}.html#excluded-topics">integrity report</a>.</p>'
        )
    if notes:
        nav_links.append('<li><a href="#run-notes">Behind this briefing</a></li>')
        notes = (
            '<section class="run-notes" id="run-notes" aria-labelledby="run-notes-title">'
            '<h2 id="run-notes-title">Behind this briefing</h2>'
            f"<h3>Sources</h3>{_coverage_html(_source_coverage(entry))}"
            f"{_LEADING_RULE.sub('', notes, count=1)}"
            '<p class="muted">Day-by-day operational counts from these integrity records are on the '
            '<a href="metrics.html">operational metrics</a> page.</p>'
            "</section>\n"
        )
    story_count = news.count('<p class="story">')
    dateline = f"{_WEEKDAYS[entry.day.weekday()]} edition"
    if story_count:
        dateline += f" · {_count_label(story_count, 'story')}"
    nav = (
        f'<nav class="section-nav" aria-label="Sections"><ul>{"".join(nav_links)}</ul></nav>\n'
        if len(nav_links) > 1 else ""
    )
    return f'<p class="dateline">{dateline}</p>\n{masthead}{nav}{"".join(sections)}{notes}'


def _history_nav(entries: list[BriefingEntry], current: BriefingEntry) -> str:
    links = []
    newest = entries[0]
    for entry in entries:
        escaped_date = html.escape(entry.slug)
        weekday = _WEEKDAYS[entry.day.weekday()][:3]
        day = (
            f'<time datetime="{escaped_date}"><span class="weekday">{weekday}</span>'
            f'<span class="monthday">{_MONTHS[entry.day.month - 1]} {entry.day.day}</span></time>'
        )
        if entry.slug == current.slug:
            label = f'<strong aria-current="date">{day}</strong>'
        elif entry.slug == newest.slug:
            label = f'<a href="index.html">{day}</a>'
        else:
            label = f'<a href="{escaped_date}.html">{day}</a>'
        links.append(f"<li>{label}</li>")
    return (
        '<nav class="history-nav" aria-label="The seven most recent briefings">'
        '<p class="history-label">Latest 7 briefings</p>'
        f"<ul>{''.join(links)}</ul>"
        "</nav>"
    )


def _status_chip(entry: BriefingEntry) -> str:
    """Summarize the publication decision and source coverage in one linked line.

    Uses the same wording as the report's decision sentence and the panel's
    Sources list, so the three surfaces agree.
    """
    coverage = _source_coverage(entry)
    warnings = []
    if entry.disposition == "ready":
        decision = entry.integrity["decision"] if entry.integrity is not None else None
        repaired = decision in APPLIED_DECISIONS
        label = "Published after automated repair" if repaired else "Passed publication checks"
        flagged = len(_published_flags(entry))
        if flagged:
            warnings.append(f"{_count_label(flagged, 'story')} flagged in review")
        if entry.repair_actions:
            warnings.append(_count_label(len(entry.repair_actions), "automatic correction"))
        if entry.advisory_findings:
            n = len(entry.advisory_findings)
            warnings.append(f"{n} advisory {'note' if n == 1 else 'notes'}")
        if entry.semantic_audit is None:
            warnings.append("No automated review recorded")
        elif not _review_complete(entry):
            warnings.append("Automated review incomplete")
        warn = repaired or bool(warnings) or coverage.state != "healthy"
        glyph, tone = ("⚠", "status-warn") if warn else ("✓", "status-ok")
        parts = [label, *warnings, coverage.label]
    else:
        glyph, label = ("🔍", "Withheld for review") if entry.disposition == "review_required" else (
            "✖", "Not published")
        tone, parts = "status-bad", [label, coverage.label]
    report_href = f"reports/{html.escape(entry.slug)}.html"
    text = html.escape(f"{glyph} " + " · ".join(parts))
    return f'<p class="status-chip {tone}"><a href="{report_href}">{text}</a></p>'


def _briefing_layout(rendered_markdown: str, metadata: str) -> str:
    """Place publication metadata between the title and the news sections.

    ``metadata`` is the status chip followed by the generation summary, so the
    page reads: title, publication decision, model and charges, corpus window.
    """
    title_end = rendered_markdown.find("</h1>")
    if title_end < 0:
        return f"{metadata}{rendered_markdown}"
    title_end += len("</h1>")
    first_section = rendered_markdown.find("<h2", title_end)
    if first_section < 0:
        return (
            f"{rendered_markdown[:title_end]}\n<hr>\n{metadata}"
            f"{rendered_markdown[title_end:]}<hr>\n"
        )
    return (
        f"{rendered_markdown[:title_end]}\n<hr>\n{metadata}"
        f"{rendered_markdown[title_end:first_section]}<hr>\n"
        f"{rendered_markdown[first_section:]}"
    )


def _generation_failure_notice(entry: BriefingEntry) -> str:
    if not entry.generation_failures:
        return '<p class="muted">No briefing prose is available for this run.</p>'
    items = "".join(
        f"<li><strong>{html.escape(MODEL_LABELS[failure.model])}:</strong> "
        f"{html.escape(FAILURE_MESSAGES[failure.reason])}</li>"
        for failure in entry.generation_failures
    )
    return (
        '<section class="generation-failure">'
        '<h2>Briefing unavailable</h2>'
        '<p>Every model tried in the fallback chain failed to produce a briefing that passed '
        'publication checks. No briefing was published for this run.</p>'
        f'<ul>{items}</ul>'
        '<p>A future retry may recover this briefing.</p></section>'
    )


def _entry_body(entry: BriefingEntry) -> str:
    status_chip = _status_chip(entry)
    if entry.disposition == "review_required":
        report_href = f"reports/{html.escape(entry.slug)}.html"
        briefing = (
            f"<h1>Daily briefing — {html.escape(entry.slug)}</h1>"
            f"<hr>{status_chip}<hr>"
            "<p>This day’s briefing did not pass automated checks and is withheld.</p>"
            f'<p>See the <a href="{report_href}">integrity report</a> for details.</p>'
        )
    elif entry.markdown is not None:
        rendered_markdown = _render_markdown(entry.markdown, _source_coverage(entry))
        summary = _generation_summary(entry)
        metadata = status_chip + (
            f'<p class="muted generation-summary">{html.escape(summary)}</p>\n' if summary else "")
        briefing = _decorate_briefing(_briefing_layout(rendered_markdown, metadata), entry)
    else:
        briefing = (
            f"<h1>Daily briefing — {html.escape(entry.slug)}</h1>"
            f"<hr>{status_chip}<hr>"
            f"{_generation_failure_notice(entry)}"
        )
    return f'<article class="briefing-content">{briefing}</article>'


_PIPELINE_ALT = (
    "Pipeline diagram. A model selects stories and writes from the evidence that code freezes "
    "for each selection. After publication checks pass, the pipeline requests automated review. "
    "Confirmed flags can lead to repairs. Only repairs that pass follow-up checks are published."
)
_ABOUT_LINKS = (
    (f"{PROJECT_URL}#readme", "Project README"),
    (f"{PROJECT_URL}/blob/main/docs/design.md", "Design notes"),
    (f"{PROJECT_URL}/tree/main/docs/adr", "Architecture decision records"),
    (f"{PROJECT_URL}/blob/main/docs/evaluation-methodology.md", "Evaluation methodology"),
    (f"{PROJECT_URL}/blob/main/docs/results/EVIDENCE-ASSETS.md", "Public evidence bundles"),
    (f"{PROJECT_URL}/blob/main/docs/jev-review.md", "Jev review and repair"),
)


def _about_section(entry: BriefingEntry | None) -> str:
    """Explain the pipeline to a first-time reader, with the day's report link."""
    report = (
        f' See this day’s <a href="reports/{html.escape(entry.slug)}.html">integrity report</a> '
        "for review coverage and published changes."
        if entry is not None else ""
    )
    items = "".join(f'<li><a href="{href}">{label}</a></li>' for href, label in _ABOUT_LINKS)
    return (
        '<section class="about" id="how-it-works" aria-labelledby="about-title">'
        '<h2 id="about-title">How this briefing is made</h2>'
        "<p>Each day the pipeline fetches a fixed list of public feeds into a frozen corpus. "
        "A language model selects stories by opaque citation handles and never sees a URL. "
        "Code validates every handle, freezes the evidence behind each story, and the model "
        "writes its summaries from that evidence alone. Code then expands the handles back to "
        "their stored destinations, so no link can point outside the corpus.</p>"
        "<p>Before publication, the pipeline asks Jev, a decision model served through OpenRouter, "
        "to check stories against their source excerpts. A second model rechecks flagged issues. "
        "A confirmed issue can trigger a revision, which must pass further checks before publication. "
        "If review is incomplete or unavailable, the original briefing can still be published."
        f"{report}</p>"
        f'<img class="pipeline" src="pipeline.svg" alt="{html.escape(_PIPELINE_ALT)}" '
        'width="1200" height="520" loading="lazy">'
        f'<ul class="about-links">{items}</ul>'
        "</section>"
    )


def _render_index(entries: list[BriefingEntry]) -> str:
    if not entries:
        return _document(
            "Daily news briefing",
            "<h1>Daily news briefing</h1><p class=\"muted\">No runs are available yet.</p>"
            + _about_section(None),
            about_href="#how-it-works",
        )
    newest = entries[0]
    body = _history_nav(entries, newest) + _entry_body(newest) + _about_section(newest)
    return _document(f"Daily briefing — {newest.slug}", body, about_href="#how-it-works")


def _render_briefing(entry: BriefingEntry, entries: list[BriefingEntry]) -> str:
    return _document(
        f"Daily briefing — {entry.slug}",
        _history_nav(entries, entry) + _entry_body(entry) + _about_section(entry),
        about_href="#how-it-works",
    )


def _count_label(n: int, noun: str) -> str:
    if n == 1:
        return f"{n} {noun}"
    if noun.endswith("y") and noun[-2:-1] not in ("a", "e", "i", "o", "u"):
        return f"{n} {noun[:-1]}ies"
    return f"{n} {noun}s"


def _duration_label(seconds: float) -> str:
    hours, rest = divmod(round(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def _model_label(model: str) -> str:
    return MODEL_LABELS.get(model, model)


def _charges_sentence(record: dict[str, Any]) -> str:
    """Every recorded model charge for the date, with its uncertainty stated.

    Generation is the fallback chain; review is Jev's initial review, repair
    generation, and follow-up. A phase whose billing never arrived is named
    rather than summed as zero, so the figure never reads as a total it is not.
    """
    rows = record["costs"]
    if not rows:
        return "Model charges were not recorded."
    known = {"generation": 0.0, "review": 0.0}
    recorded: set[str] = set()
    unreported: list[str] = []
    unknown_calls = 0
    for cost in rows:
        group = "generation" if cost["phase"] == "generation" else "review"
        recorded.add(group)
        if cost["reported_cost_usd"] is None:
            unreported.append(group)
        else:
            known[group] += cost["reported_cost_usd"]
        if cost["unknown_cost_calls"]:
            unknown_calls += cost["unknown_cost_calls"]
    sentence = f"Model charges: ${known['generation'] + known['review']:.4f}"
    if recorded == {"generation", "review"}:
        sentence += f" (generation ${known['generation']:.4f}, review ${known['review']:.4f})"
    elif recorded == {"review"}:
        sentence += " for review; the generation charge was not recorded"
    if unreported:
        sentence += f", with the {' and '.join(dict.fromkeys(unreported))} charge not reported"
    elif unknown_calls:
        sentence += f", plus {_count_label(unknown_calls, 'call')} of unknown cost"
    return sentence + "."


def _generation_summary(entry: BriefingEntry) -> str:
    """One plain sentence pair for readers: which model wrote the day, how long it took, what it cost.

    Shown under the briefing's status line, before the corpus window, and in
    the integrity report's summary box.
    Model identifiers, a duration, and dollar figures only; the figures come
    from the validated integrity record and never from model text.
    """
    record = entry.integrity
    provenance = entry.provenance
    if provenance is None and record is not None and record["generation"] is not None:
        provenance = parse_provenance(record["generation"])
    seconds = generation_seconds(record["generation_timing"]) if record is not None else None
    public = entry.disposition in PAGE_DISPOSITIONS
    if public and provenance is None and seconds is None and not (record and record["costs"]):
        # A published day from before any of this was recorded: nothing to say.
        # An unpublished day always states what its attempts cost, even when
        # that is "not recorded", because the cost of a failed day is the one
        # figure a reader most needs.
        return ""
    if provenance is not None:
        opening = (f"Generated by {_model_label(provenance.model)} via "
                   f"{PROVIDER_LABELS.get(provenance.provider, provenance.provider)}")
        # A repair call that failed, or whose result was rejected, changed
        # nothing a reader sees, so only an applied repair is credited.
        repair = (parse_provenance(record["repair_generation"])
                  if record is not None and record["repair_generation"] is not None
                  and record["decision"] in APPLIED_DECISIONS else None)
        if repair is not None and repair.model != provenance.model:
            opening += f", with repairs by {_model_label(repair.model)}"
        if seconds is not None:
            opening += f" in {_duration_label(seconds)}"
    elif public:
        opening = "The generating model was not recorded"
        if seconds is not None:
            opening += f"; generation took {_duration_label(seconds)}"
    else:
        opening = "No model produced this briefing"
        if seconds is not None:
            opening += f"; the attempts took {_duration_label(seconds)}"
    sentences = [opening + "."]
    if seconds is None:
        sentences.append("Generation time was not recorded.")
    sentences.append(_charges_sentence(record) if record is not None else "Model charges were not recorded.")
    return " ".join(sentences)


def _provenance_line(provenance: Provenance, lead: str = "Generated by") -> str:
    """Compact per-run generation summary for the integrity report's operator records.

    Model identifiers and counts only — the same public-facing content the
    provenance object carries, never prompt text, corpus text, or a URL. The
    reader-facing page shows only ``_generation_summary``.
    """
    segments = [f"{lead} {provenance.provider} / {provenance.model}"]
    if provenance.attempt_count > 1:
        segments.append(f"fallback position {provenance.attempt_index} of {provenance.attempt_count}")
    segments.append(_count_label(provenance.selection_corrections, "selection correction"))
    segments.append(_count_label(provenance.prose_corrections, "prose correction"))
    segments.append(_count_label(provenance.repair_action_count, "total repair action"))
    return (f'<p class="muted provenance">{html.escape(", ".join(segments))}.</p>'
            f'<p class="muted provenance">Prompt SHA-256: {html.escape(provenance.prompt_sha256)}</p>')


def _excluded_topics(entry: BriefingEntry) -> str:
    """Render the exclusion log of a published briefing for its integrity report.

    Withheld and failed runs publish no briefing prose, so they show no log.
    """
    if entry.disposition == "review_required" or entry.markdown is None:
        return ""
    rendered = _CITATION_RUN.sub(_source_chips, _render_markdown(entry.markdown))
    notes_start = _RUN_NOTES_START.search(rendered)
    if notes_start is None:
        return ""
    _notes, excluded = _split_excluded_topics(rendered[notes_start.start():])
    if not excluded:
        return ""
    heading = excluded.replace("<h3>", '<h2 id="excluded-topics">', 1).replace("</h3>", "</h2>", 1)
    return f'<section class="excluded-topics">{heading}</section>'


def _render_report(
    entry: BriefingEntry,
    entries: list[BriefingEntry],
    manifest_dates: frozenset[str] = frozenset(),
) -> str:
    """Lead with what a reader needs; keep operator records in collapsed blocks.

    Order: the decision sentence; what changed in the published briefing; the
    stories review flagged; the exclusion log; the sources; then operator
    records (decision record, action ledger, review statistics, checker notes,
    provenance and costs) inside <details>.
    """
    newest = entries[0]
    briefing_href = "index.html" if entry.slug == newest.slug else f"{entry.slug}.html"
    coverage = _source_coverage(entry)
    public = entry.disposition in PAGE_DISPOSITIONS
    lead, detail = _decision_sentence(entry)
    summary = _generation_summary(entry)
    parts = [
        f'<p><a href="../{briefing_href}">← Back to briefing</a></p>',
        f"<h1>Integrity report — {html.escape(entry.slug)}</h1>",
        '<section class="integrity-summary" aria-label="Publication decision">'
        f'<p class="decision"><strong>{html.escape(lead)}</strong>'
        + (f" {html.escape(detail)}" if detail else "")
        + "</p>"
        f'<p class="decision-facts">{html.escape(_checker_line(entry))} '
        f'Sources: <a href="#sources">{html.escape(coverage.label)}</a>.</p>'
        + (f'<p class="generation-facts">{html.escape(summary)}</p>' if summary else "")
        + "</section>",
    ]
    if entry.generation_failures:
        parts.append(_generation_failure_notice(entry))
    if public:
        parts.append(_what_changed(entry))
        parts.append(_stories_flagged(entry))
    if entry.findings:
        parts.append('<section class="checker-findings"><h2>Checker findings</h2>'
                     + _findings_html(entry.findings) + "</section>")
    excluded_topics = _excluded_topics(entry)
    if excluded_topics:
        parts.append(excluded_topics)
    parts.append(
        '<section class="corpus-health" id="sources" aria-labelledby="sources-title">'
        '<h2 id="sources-title">Sources</h2>'
        f"{_coverage_html(coverage)}{_source_counts(entry)}</section>"
    )
    operator = [
        ("Decision record", _decision_record(entry)),
        ("Action ledger", _action_ledger(entry)),
        ("Review statistics",
         _render_semantic_audit(entry.semantic_audit, entry.integrity) if entry.semantic_audit else ""),
        ("Checker notes", _findings_html(entry.advisory_findings) if entry.advisory_findings else ""),
        ("Provenance and costs", _provenance_and_costs(entry)),
    ]
    parts.append('<section class="operator-records" aria-labelledby="operator-title">'
                 '<h2 id="operator-title">Records for operators</h2>')
    for title, body in operator:
        if body:
            parts.append(f"<details><summary>{title}</summary>{body}</details>")
    parts.append("</section>")
    data_links = [
        f'<a href="{html.escape(entry.slug)}.json">This day\u2019s public record (JSON)</a> — '
        "the stored Markdown when one exists, review scores, repair outcomes, and costs for "
        "this date.",
        '<a href="../history.json">Seven-day history (JSON)</a> — the same records for every '
        "retained date; the input the next build merges.",
    ]
    if entry.slug in manifest_dates:
        # The day record stays first; the manifest follows it.
        data_links.insert(1, f'<a href="../manifests/{html.escape(entry.slug)}.json">'
                             "Download audit manifest (JSON)</a> — corpus membership, canonical "
                             "destinations, provenance, and content hashes; source-owned titles and "
                             "excerpts are not included.")
    parts.extend(f'<p class="audit-artifact">{link}</p>' for link in data_links)
    return _document(
        f"Integrity report — {entry.slug}",
        "\n".join(parts),
        asset_prefix="../",
        about_href="../index.html#how-it-works",
    )


def _checker_line(entry: BriefingEntry) -> str:
    """State the deterministic checker's result under its own name."""
    count = entry.findings_count
    if entry.disposition == "review_required":
        return (f"Deterministic checker: {_count_label(count, 'finding')} "
                f"{'requires' if count == 1 else 'require'} review.")
    if entry.disposition != "ready":
        return ("Deterministic checker: no findings are recorded for unpublished runs; "
                "a zero count does not mean a candidate passed.")
    line = f"Deterministic checker: {_count_label(count, 'finding')}"
    if entry.advisory_findings:
        n = len(entry.advisory_findings)
        line += f", {n} advisory {'note' if n == 1 else 'notes'}"
    elif count == 0:
        line += "; all contract checks passed"
    return line + "."


def _findings_html(findings: tuple[ReviewFinding, ...]) -> str:
    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.check] = counts.get(finding.check, 0) + 1
    rows = "".join(f'<tr><td>{html.escape(check.replace("_", " "))}</td><td>{count}</td></tr>'
                   for check, count in counts.items())
    items = "".join(
        f'<li><strong>{html.escape(finding.check.replace("_", " "))}</strong>: '
        f"{html.escape(finding.message)} "
        + (html.escape(f"{finding.context.section} — {finding.context.headline}")
           if finding.context is not None else "")
        + "</li>"
        for finding in findings
    )
    return ('<table><caption>Recorded deterministic findings</caption><thead><tr>'
            f'<th>Check</th><th>Count</th></tr></thead><tbody>{rows}</tbody></table>'
            f"<ul>{items}</ul>")


_FLAG_LABELS = frozenset({"confirmed", "unconfirmed"})
_CHECK_PHRASES = {
    "unsafe_grouping": "unrelated events grouped as one story",
    "unsupported_claim": "a claim its sources do not support",
    "strengthened_claim": "a claim stated more strongly than its sources",
    "reversed_claim": "a claim that reverses what its sources say",
    "duplicate": "repeats another story",
}


def _flags_by_story(checks: list[dict[str, Any]]) -> dict[StoryPosition, list[dict[str, Any]]]:
    """Group flagged checks by story; a disputed score is not a flag."""
    flags: dict[StoryPosition, list[dict[str, Any]]] = {}
    for check in checks:
        if check["confirmation_label"] in _FLAG_LABELS:
            for position in check["positions"]:
                flags.setdefault(_position(position), []).append(check)
    return flags


def _published_story_keys(audit: dict[str, Any]) -> list[StoryPosition]:
    return [_position(t["position"]) for t in audit["topics"] if t["position"]["bucket"] == "sections"]


def _published_flags(entry: BriefingEntry) -> set[StoryPosition]:
    """Published stories that still carry a flag in the review of the published text."""
    audit = entry.semantic_audit
    if audit is None or entry.disposition not in PAGE_DISPOSITIONS:
        return set()
    published = set(_published_story_keys(audit))
    initial = set(_flags_by_story(audit["checks"]))
    if entry.integrity is None or entry.integrity["decision"] not in APPLIED_DECISIONS:
        return initial & published
    # The follow-up review assessed the published text, except stories whose
    # repair was withheld: they kept their original prose, so the initial
    # review still describes them.
    withheld = {_position(t["position"]) for t in audit["topics"] if t["repair_status"] == "rejected"}
    followup = set(_flags_by_story(audit.get("followup_checks", audit["checks"])))
    return ((followup - withheld) | (initial & withheld)) & published


def _review_complete(entry: BriefingEntry) -> bool:
    audit = entry.semantic_audit
    record = entry.integrity
    if record is not None and record["initial_review"] is not None:
        return bool(record["initial_review"]["status"] == "complete")
    return audit is not None and audit["status"] == "complete"


def _withheld_reason(entry: BriefingEntry, reflagged: int) -> str:
    reasons = entry.integrity["reasons"] if entry.integrity is not None else []
    if "followup_flag" in reasons and reflagged:
        story = "story was" if reflagged == 1 else "stories were"
        return f"{_number_word(reflagged)} {story} re-flagged"
    return next((READER_REASON_PHRASES[code] for code in reasons), "")


def _decision_sentence(entry: BriefingEntry) -> tuple[str, str]:
    """Return the report's lead (the decision) and its reason in plain words."""
    record = entry.integrity
    decision = record["decision"] if record is not None else None
    audit = entry.semantic_audit
    if entry.disposition not in PAGE_DISPOSITIONS:
        if entry.generation_failures:
            return "Not published.", "Every model tried failed to produce a briefing that passed the checks."
        reason = next((READER_REASON_PHRASES[code] for code in (record or {}).get("reasons", [])
                       if code in {"review_required", "rejected", "no_result"}),
                      _UNPUBLISHED_PHRASES.get(entry.disposition, READER_REASON_PHRASES["no_result"]))
        return "Not published.", reason[0].upper() + reason[1:] + "."
    if entry.disposition == "review_required":
        return "Withheld for review.", (
            f"The deterministic checker recorded {_count_label(entry.findings_count, 'finding')} "
            "that need a person to review them before publication.")
    topics = {_position(t["position"]): t for t in audit["topics"]} if audit else {}
    applied = [t for t in topics.values() if t["repair_status"] == "applied"]
    corrections = len(entry.repair_actions)
    withheld = [key for key, t in topics.items() if t["repair_status"] == "rejected"]
    if decision in APPLIED_DECISIONS:
        lead = f"Published with automated repairs to {_number_word(len(applied))} " + (
            "story." if len(applied) == 1 else "stories.")
    elif decision in ("original_retained", "candidate_retained"):
        lead = "Published as originally generated." if not corrections else (
            f"Published as generated, after {_count_label(corrections, 'automatic correction')} by code.")
    elif decision == "historical_unknown":
        lead = "Published; how this decision was made was not fully recorded."
    else:
        lead = "Published."
    if audit is None:
        return lead, "No automated story review was recorded for this day."
    published = _published_story_keys(audit)
    initial = _flags_by_story(audit["checks"])
    flagged = [key for key in published if key in initial]
    total, count = len(published), len(flagged)
    complete = _review_complete(entry)
    unconfirmed = all(c["confirmation_label"] == "unconfirmed" for key in flagged for c in initial[key])
    if not complete:
        detail = "Automated review did not finish"
        detail += (f"; it flagged {count} of {total} stories"
                   + (" without confirming them" if unconfirmed else "")) if count else (
            " and flagged none of the stories it checked")
    elif count:
        detail = f"Automated review flagged {count} of {total} stories"
    else:
        detail = f"Automated review checked all {total} stories and flagged none"
    followup = _flags_by_story(audit.get("followup_checks", []))
    if decision is None:
        return lead, detail + ". Detailed decision records are not available for this day."
    if count:
        attempted = [key for key in flagged if topics[key]["repair_status"] in ("rejected", "failed", "candidate")]
        if decision == "partial_applied":
            why = _withheld_reason(entry, sum(key in followup for key in withheld))
            detail += (f"; {_number_word(len(applied))} {'repair' if len(applied) == 1 else 'repairs'} "
                       f"passed a second review, and {_number_word(len(withheld))} "
                       f"{'was' if len(withheld) == 1 else 'were'} withheld"
                       + (f" because {why}" if why else ""))
        elif decision == "repaired_applied":
            detail += "; the repair passed a second review" if len(applied) == 1 else (
                "; the repairs passed a second review")
        elif decision == "candidate_retained":
            detail += "; a repaired version passed a second review but was not applied"
        elif attempted:
            why = _withheld_reason(entry, sum(key in followup for key in attempted))
            detail += "; a repair was attempted and withheld" + (f" because {why}" if why else "")
        else:
            why = _withheld_reason(entry, 0)
            skip = not why or (not complete and why == READER_REASON_PHRASES["incomplete_review"])
            detail += "; no repair was attempted" + ("" if skip else f" because {why}")
    detail += "."
    if decision in APPLIED_DECISIONS:
        repaired = {_position(t["position"]) for t in applied} | set(withheld)
        others = [key for key in published if key in followup and key not in repaired]
        if others:
            detail += (f" The second review flagged {_number_word(len(others))} other "
                       + ("story, which was" if len(others) == 1 else "stories, which were")
                       + " published unchanged.")
    return lead, detail


def _what_changed(entry: BriefingEntry) -> str:
    """Show only the changes that reached the published briefing."""
    parts = ['<section class="what-changed" id="what-changed"><h2>What changed in the published briefing</h2>']
    audit = entry.semantic_audit
    applied = [t for t in audit["topics"] if t["repair_status"] == "applied"] if audit else []
    checks = audit["checks"] if audit else []
    for topic in applied:
        old, new = topic["original"], topic["changed"]
        parts.append(f'<section class="story-change"><h3>{html.escape(old["headline"])}</h3>')
        removed = [c for c in checks if c["after_basis"] == "citation_removed"
                   and _position(c["positions"][0]) == _position(topic["position"])]
        for check in removed:
            parts.append("<p>Source removed: " + " · ".join(
                f"<del>{link}</del>" for link in _citation_links(check)) + "</p>")
        if topic["removed_evidence_count"] and not removed:
            parts.append(f"<p>{_count_label(topic['removed_evidence_count'], 'source')} removed.</p>")
        if new is not None and (new["headline"] != old["headline"] or new["prose"] != old["prose"]):
            old_head, new_head = _word_diff(old["headline"], new["headline"])
            old_prose, new_prose = _word_diff(old["prose"], new["prose"])
            parts.append(
                '<div class="diff"><p class="diff-label">Before</p>'
                f"<p><strong>{old_head}</strong></p><p>{old_prose}</p>"
                '<p class="diff-label">After (published)</p>'
                f"<p><strong>{new_head}</strong></p><p>{new_prose}</p></div>"
            )
        parts.append("</section>")
    if entry.repair_actions:
        parts.append(
            f"<p>Code made {_count_label(len(entry.repair_actions), 'automatic correction')} "
            "while generating the briefing, before review:</p><ul class=\"correction-list\">"
            + "".join(
                f"<li><strong>{html.escape(_story_path_label(a.get('path', '')))}</strong> — "
                f"{html.escape(a.get('reason', ''))}</li>"
                for a in entry.repair_actions)
            + "</ul>"
        )
    if not applied and not entry.repair_actions:
        parts.append("<p>Nothing. Review did not change the briefing; it was published as generated.</p>"
                     if audit is not None else
                     "<p>Nothing was recorded as changed after generation.</p>")
    parts.append("</section>")
    return "".join(parts)


def _story_path_label(path: str) -> str:
    """Turn "topics.US News[2]" into "US News, story 3"; other paths stay as recorded."""
    try:
        position = StoryPosition.from_path(path)
    except ValueError:
        return path
    noun = "story" if position.bucket == "sections" else "excluded topic"
    return f"{position.section}, {noun} {position.index + 1}"


def _citation_links(check: dict[str, Any]) -> list[str]:
    links = []
    for url in check["citation_urls"]:
        host = urlsplit(url).hostname or "source"
        label = "HN discussion" if host == "news.ycombinator.com" else f"Article · {host}"
        links.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>')
    return links


def _problem_phrases(key: StoryPosition, flags: list[dict[str, Any]], checks: list[dict[str, Any]]) -> list[str]:
    phrases = []
    citations = [c for c in flags if c["check"] == "irrelevant_citation"]
    if citations:
        flagged = len({c["evidence_index"] for c in citations})
        total = sum(c["check"] == "irrelevant_citation" and any(_position(p) == key for p in c["positions"])
                    for c in checks)
        sources = "source" if flagged == 1 and total <= 1 else "sources"
        scope = f"{_number_word(flagged)} of {_number_word(total)} {sources}" if total > flagged else (
            f"{_number_word(flagged)} {sources}" if flagged > 1 else "its only source")
        phrases.append(scope + " judged off-topic"
                       + (" (not confirmed)" if all(c["confirmation_label"] == "unconfirmed" for c in citations)
                          else ""))
    for kind, phrase in _CHECK_PHRASES.items():
        group = [c for c in flags if c["check"] == kind]
        if group:
            phrases.append(phrase + (" (not confirmed)" if all(
                c["confirmation_label"] == "unconfirmed" for c in group) else ""))
    return phrases


def _story_outcome(topic: dict[str, Any], reflagged: bool) -> str:
    status = topic["repair_status"]
    if status == "applied":
        return "repair published"
    if status == "rejected":
        if reflagged:
            return "repair attempted, re-flagged, not published"
        return "removal proposed, not published" if topic["removed_evidence_count"] else (
            "repair attempted, not published")
    if status == "candidate":
        return "repair passed a second review but was not applied"
    if status == "failed":
        return "repair attempt failed; published unchanged"
    if status == "skipped":
        return "repair skipped; published unchanged"
    if topic["position"]["bucket"] == "excluded_topics":
        return "no repair attempted"
    return "no repair attempted; published unchanged"


def _stories_flagged(entry: BriefingEntry) -> str:
    """List each flagged story once, in plain language, with what happened to it."""
    parts = ['<section class="stories-flagged" id="stories-flagged"><h2>Stories flagged</h2>']
    audit = entry.semantic_audit
    if audit is None:
        parts.append("<p>No automated story review was recorded for this day.</p></section>")
        return "".join(parts)
    initial = _flags_by_story(audit["checks"])
    followup = _flags_by_story(audit.get("followup_checks", []))
    items = []
    disputed = sum(c["confirmation_label"] == "disputed" for c in audit["checks"])
    for topic in audit["topics"]:
        key = _position(topic["position"])
        if key not in initial and key not in followup and topic["repair_status"] == "unchanged":
            continue
        phrases = _problem_phrases(key, initial.get(key, []), audit["checks"])
        if not phrases and key in followup:
            phrases = [p + " in the second review"
                       for p in _problem_phrases(key, followup[key], audit.get("followup_checks", []))]
        if not phrases:
            phrases = ["flagged for repair"]
        tag = ' <span class="story-tag">excluded topic</span>' if topic["position"]["bucket"] != "sections" else ""
        items.append(
            f'<li><a href="#{_position(topic["position"]).anchor_id()}"><strong>'
            f'{html.escape(topic["original"]["headline"])}</strong></a>{tag}: '
            f"{html.escape('; '.join(phrases))}; {html.escape(_story_outcome(topic, key in followup))}</li>"
        )
    if items:
        parts.append(f'<ul class="flag-list">{"".join(items)}</ul>')
    else:
        parts.append("<p>None. Automated review confirmed no problems.</p>" if _review_complete(entry)
                     else "<p>None among the questions answered; the review did not finish.</p>")
    if disputed:
        noun = "other possible problem" if items else "possible problem"
        parts.append(f'<p class="muted">{_count_label(disputed, noun)} '
                     f"{'was' if disputed == 1 else 'were'} not confirmed by a second, independent check; "
                     f"{'it is' if disputed == 1 else 'they are'} counted only in the review statistics.</p>")
    parts.append('<p class="muted">Flags are automated judgments against short source excerpts; '
                 "they can be wrong in either direction.</p></section>")
    return "".join(parts)


def _decision_record(entry: BriefingEntry) -> str:
    record = entry.integrity
    if record is None:
        return (
            '<p class="muted">Historical publication decision and phase records unavailable. '
            "Legacy scores and repair statuses do not establish a verified publication decision.</p>"
        )
    parts = [
        f"<p><strong>{INTEGRITY_DECISION_MESSAGES[record['decision']]}</strong></p>",
        f"<p>{html.escape(_reasons(record['reasons']))}</p>",
    ]
    if entry.disposition not in PAGE_DISPOSITIONS:
        return "\n".join(parts)
    audit = entry.semantic_audit
    if audit:
        outcomes: dict[str, int] = {}
        for topic in audit["topics"]:
            status = topic["repair_status"]
            if status != "unchanged":
                outcomes[status] = outcomes.get(status, 0) + 1
        if outcomes:
            parts.append('<p><strong>Repair outcomes by story:</strong> ' + '; '.join(
                f'{count} {status}' for status, count in outcomes.items()) + '.</p>')
        applied = [t for t in audit["topics"] if t["repair_status"] == "applied"]
        changed = sum(t["changed"] != t["original"] or t["removed_evidence_count"] > 0 for t in applied)
        removed = sum(t["removed_evidence_count"] for t in applied)
        repair_published = record["decision"] in APPLIED_DECISIONS
        remaining = audit.get("followup_checks", []) if repair_published else audit["checks"]
        flags = sum(c["confirmation_label"] != "not_flagged" for c in remaining)
        parts.append('<p>Published since semantic-review baseline: <strong>'
                     + _count_label(changed, "story") + ' changed; '
                     + _count_label(removed, "source item") + ' removed</strong>.</p>')
        if record["decision"] == "partial_applied":
            # Withheld stories kept original prose, so their initial assessment still describes them.
            withheld = {_position(t["position"]) for t in audit["topics"] if t["repair_status"] == "rejected"}

            def touches(check: dict[str, Any]) -> bool:
                return any(_position(p) in withheld for p in check["positions"])
            kept = sum(c["confirmation_label"] != "not_flagged" for c in audit["checks"] if touches(c))
            assessed = sum(c["confirmation_label"] != "not_flagged"
                           for c in audit.get("followup_checks", []) if not touches(c))
            withheld_flags = sum(c["confirmation_label"] != "not_flagged"
                                 for c in audit.get("followup_checks", []) if touches(c))
            parts.append(f'<p>Published briefing: <strong>{_count_label(assessed, "semantic flag")}</strong> '
                         'on repaired and unaffected stories (follow-up assessment); '
                         f'<strong>{_count_label(kept, "semantic flag")}</strong> on stories that kept '
                         'their original prose (initial assessment).</p>')
            parts.append(f'<p>Withheld repairs: {_count_label(withheld_flags, "semantic flag")} '
                         'in follow-up assessment.</p>')
        else:
            scope = "follow-up assessment" if repair_published else "initial assessment"
            parts.append(f'<p>Published briefing: <strong>{_count_label(flags, "semantic flag")}</strong> '
                         f'({scope}).</p>')
        if not repair_published and "followup_checks" in audit:
            candidate_flags = sum(c["confirmation_label"] != "not_flagged"
                                  for c in audit["followup_checks"])
            parts.append(f'<p>Unpublished candidate: {_count_label(candidate_flags, "semantic flag")} '
                         'in follow-up assessment.</p>')
    gate = "passed" if entry.disposition == "ready" else "review required"
    parts.append(f'<p>Deterministic gate: <strong>{gate}</strong>; '
                 f'{_count_label(entry.findings_count, "actionable finding")} on published artifact.</p>')
    followup_label = "Follow-up review" if record["decision"] in APPLIED_DECISIONS else "Candidate follow-up"
    for field, label in (("initial_review", "Initial review"), ("followup_review", followup_label)):
        coverage = record[field]
        if coverage is None:
            parts.append(f'<p>{label}: unavailable / not attempted.</p>')
        else:
            parts.append(f'<p>{label}: <strong>{coverage["status"]}</strong>; '
                         f'questions {coverage["returned"]}/{coverage["planned"]}; '
                         f'confirmations {coverage["confirmation_returned"]}/'
                         f'{coverage["confirmation_required"]}.</p>')
    if any(record[field] is not None and record[field]["status"] != "complete"
           for field in ("initial_review", "followup_review")):
        parts.append('<p><strong>Unassessed questions / missing confirmations unresolved.</strong></p>')
    return "\n".join(parts)


def _action_ledger(entry: BriefingEntry) -> str:
    if entry.disposition not in PAGE_DISPOSITIONS:
        return ""
    parts: list[str] = []
    if entry.repair_actions:
        items = "".join(
            f"<li><strong>{html.escape(action.get('action', ''))}</strong> "
            f"{html.escape(action.get('path', ''))} — {html.escape(action.get('reason', ''))}</li>"
            for action in entry.repair_actions
        )
        parts.append('<section class="repair-log">'
                     f"<h3>Automated repair actions ({len(entry.repair_actions)})</h3>"
                     f"<ol>{items}</ol></section>")
    record = entry.integrity
    if record is None:
        return "\n".join(parts)
    if record["actions"]:
        topics = {
            _position(t["position"]): t for t in (entry.semantic_audit or {}).get("topics", [])
        }
        parts.append('<section class="action-ledger"><h3>Action ledger</h3><ol>')
        for action in record["actions"]:
            subjects = []
            for position in action["positions"]:
                topic = topics.get(_position(position))
                if topic:
                    subjects.append(
                        f'<a href="#{_position(position).anchor_id()}">{html.escape(topic["original"]["headline"])}</a>'
                    )
            parts.append(
                f'<li id="{action["id"]}"><strong>{html.escape(action["actor"])}: '
                f"{html.escape(action['action'].replace('_', ' '))} — {action['outcome']}</strong> "
                + " · ".join(subjects)
                + f"<p>{html.escape(_reasons(action['reasons']))}</p></li>"
            )
        parts.append("</ol></section>")
    artifacts = {a["id"] for a in record["artifacts"]}
    parts.append('<p>First complete initial prose baseline: '
                 + ('recorded by hash; earlier corrections appear in the ledger.' if 'initial_prose' in artifacts
                    else 'unavailable; change counts do not reconstruct all generation corrections.') + '</p>')
    parts.append('<p>Change counts compare the first ready semantic-review briefing with the published result. '
                 'Actions include code bookkeeping and validation; they are not paid model requests.</p>')
    outcomes: dict[str, int] = {}
    for action in record["actions"]:
        status = action["outcome"]
        outcomes[status] = outcomes.get(status, 0) + 1
    if outcomes:
        parts.append('<p>Recorded action outcomes: ' + '; '.join(
            f'{count} {status}' for status, count in outcomes.items()) + '.</p>')
    return "\n".join(parts)


def _repair_outcome(entry: BriefingEntry) -> str:
    """Say what became of a recorded repair call.

    A recorded call proves only that a repair was attempted. The publication
    decision and the per-story statuses say whether its prose was published,
    so the operator records never label a rejected or failed call as generation.
    """
    assert entry.integrity is not None
    topics = entry.semantic_audit["topics"] if entry.semantic_audit is not None else []
    followup = _flags_by_story(entry.semantic_audit.get("followup_checks", [])) if entry.semantic_audit else {}
    applied, rejected, failed = (sum(t["repair_status"] == status for t in topics)
                                 for status in ("applied", "rejected", "failed"))
    reflagged = sum(_position(t["position"]) in followup for t in topics if t["repair_status"] == "rejected")
    why = _withheld_reason(entry, reflagged)
    because = f" because {why}" if why else ""
    decision = entry.integrity["decision"]
    if decision == "repaired_applied":
        return f"applied to {_count_label(applied, 'story')}."
    if decision == "partial_applied":
        return (f"partially applied; published for {_count_label(applied, 'story')} "
                f"and withheld from {_count_label(rejected, 'story')}{because}.")
    if rejected or failed:
        # A retained round can reject one story's prose and fail another's; name both.
        outcomes = [(label, n) for label, n in (("rejected", rejected), ("failed", failed)) if n]
        verdict = outcomes[0][0] if len(outcomes) == 1 else " and ".join(
            f"{label} for {_count_label(n, 'story')}" for label, n in outcomes)
        kept = rejected + failed
        return (f"{verdict}; {_count_label(kept, 'story')} "
                f"kept {'its' if kept == 1 else 'their'} original prose{because}.")
    return f"not applied{because}."


def _provenance_and_costs(entry: BriefingEntry) -> str:
    record = entry.integrity
    if record is None:
        return _provenance_line(entry.provenance) if entry.provenance is not None else ""
    parts: list[str] = []
    if entry.disposition in PAGE_DISPOSITIONS:
        original = parse_provenance(record["generation"]) if record["generation"] is not None else None
        if original is not None:
            parts.append("<h3>Original generation</h3>" + _provenance_line(original))
        repair = parse_provenance(record["repair_generation"]) if record["repair_generation"] is not None else None
        if repair is not None:
            parts.append("<h3>Repair attempt</h3>"
                         f'<p class="provenance">Repair outcome: {html.escape(_repair_outcome(entry))}</p>'
                         + _provenance_line(repair, "Repair call to"))
        parts.append("<h3>Recorded phases and costs</h3><ol>")
        for phase in record["phases"]:
            times = " — ".join(x for x in (phase["started_at"], phase["completed_at"]) if x)
            parts.append(
                f"<li>{phase['sequence']}: {phase['phase'].replace('_', ' ')} — "
                f"<strong>{phase['status']}</strong> {html.escape(times)} "
                f"{html.escape(_reasons(phase['reasons']))}</li>"
            )
        parts.append(
            "</ol><p>Phase order records execution; it does not imply measured durations.</p>"
        )
        timing = record["generation_timing"]
        seconds = generation_seconds(timing)
        parts.append(
            "<p>Generation timing: not recorded.</p>" if timing is None or seconds is None else
            f"<p>Generation timing (every attempt in the fallback chain): {html.escape(timing['started_at'])} — "
            f"{html.escape(timing['completed_at'])}, {_duration_label(seconds)}.</p>"
        )
        for cost in record["costs"]:
            phase_label = (
                "generation (every attempt in the fallback chain)"
                if cost["phase"] == "generation"
                else cost["phase"].replace("_", " ")
            )
            spend = (
                "unavailable"
                if cost["reported_cost_usd"] is None
                else f"${cost['reported_cost_usd']:.4f}"
            )
            unknown = (
                "unavailable"
                if cost["unknown_cost_calls"] is None
                else str(cost["unknown_cost_calls"])
            )
            parts.append(
                f"<p>{phase_label}: reported {spend}; unknown billing calls: {unknown}.</p>"
            )
        if record["artifacts"]:
            parts.append("<h3>Artifact digests (SHA-256)</h3><ul>" + "".join(
                f"<li>{html.escape(a['id'].replace('_', ' '))}: <code>{html.escape(a['sha256'])}</code></li>"
                for a in record["artifacts"]) + "</ul>")
    if record["workflow_run_id"] is not None:
        parts.append(
            f'<p><a href="{PROJECT_URL}/actions/runs/{record["workflow_run_id"]}">Originating workflow</a></p>'
        )
    return "\n".join(parts)


def _source_counts(entry: BriefingEntry) -> str:
    """Per-source counts for operators, collapsed under the shared Sources list."""
    record = entry.integrity
    if record is None or record["corpus_health"] is None:
        return ""
    messages = {
        "fetch_error": "fetch failed",
        "empty_source": "empty source",
        "no_dated_entries": "no dated entries",
        "no_window_entries": "no entries in date window",
        "entries_filtered": "entries filtered",
        "undated_entries": "some entries undated",
    }
    health = record["corpus_health"]
    degraded = degraded_health_records(health)
    parts = ["<details><summary>All source counts</summary>"]
    quiet = [row for row in health if row["status"] == "quiet" and row not in degraded]
    if quiet:
        parts.append('<p>Quiet sources returned valid dated entries outside the window or filtered by policy: '
                     + html.escape("; ".join(row["source_id"] for row in quiet)) + '.</p>')
    parts.append("<ul>")
    for row in health:
        parts.append(
            f"<li>{html.escape(row['source_id'])} ({html.escape(row['category'])}): "
            f"{row['status']}; {messages.get(row['reason'], 'healthy')}; "
            f"{row['parsed_entries']} parsed / {row['dated_entries']} dated / "
            f"{row['retained_entries']} retained.</li>"
        )
    parts.append("</ul></details>")
    return "\n".join(parts)


def _reasons(codes: list[str]) -> str:
    return "; ".join(INTEGRITY_REASON_MESSAGES[c] for c in codes)


def _word_diff(old: str, new: str) -> tuple[str, str]:
    left, right = [], []
    before, after = re.findall(r"\S+\s*", old), re.findall(r"\S+\s*", new)
    for operation, i, j, k, end in difflib.SequenceMatcher(
        None, before, after, autojunk=False
    ).get_opcodes():
        x, y = html.escape("".join(before[i:j])), html.escape("".join(after[k:end]))
        left.append(x if operation == "equal" else f"<del>{x}</del>" if x else "")
        right.append(y if operation == "equal" else f"<ins>{y}</ins>" if y else "")
    return "".join(left), "".join(right)


def _score_text(check: dict[str, Any], prefix: str = "") -> str:
    probability = check[prefix + "probability"]
    confirmation = check[prefix + "confirmation_probability"]
    second = "—" if confirmation is None else f"{confirmation:.2f}"
    label = check[prefix + "confirmation_label"] or "unavailable"
    return f"{probability:.2f} / {second} ({html.escape(label.replace('_', ' '))})"


def _render_semantic_audit(audit: dict[str, Any], integrity: dict[str, Any] | None = None) -> str:
    topics = {_position(t["position"]): t for t in audit["topics"]}
    checks = audit["checks"]
    categories = (
        ("irrelevant_citation", "Citation irrelevance probability"),
        ("unsafe_grouping", "Story grouping"),
        ("unsupported_claim", "Unsupported claims"),
        ("strengthened_claim", "Overstated claims"),
        ("reversed_claim", "Reversed meaning"),
        ("duplicate", "Duplicates"),
    )
    names = dict(categories)
    action_subjects = {
        _position(position)
        for action in (integrity or {}).get("actions", [])
        for position in action["positions"]
    }
    parts = [
        '<section class="semantic-audit">',
        "<p>Automated review checks and repairs: preliminary judgments against frozen excerpts; "
        "agreement does not prove correctness. Scores read initial / confirmation probability.</p>",
    ]
    for key, topic in topics.items():
        related = [
            c
            for c in checks
            if any(_position(p) == key for p in c["positions"])
            and c["confirmation_label"] != "not_flagged"
        ]
        new, old = topic["changed"], topic["original"]
        if not related and topic["repair_status"] == "unchanged" and key not in action_subjects:
            continue
        position = topic["position"]
        location = f"{position['section']}, slot {position['index'] + 1}"
        parts.append(
            f'<section class="story-change" id="{_position(position).anchor_id()}"><h3>{html.escape(location)} — '
            f"{html.escape(old['headline'])}</h3><p><strong>{topic['repair_status']}</strong></p>"
        )
        for check in related:
            parts.append(f"<p>{names[check['check']]}: {_score_text(check)}.</p>")
            if check["check"] == "irrelevant_citation" and check["after_basis"] != "citation_removed":
                parts.append(f'<p>Flagged source item {check["evidence_index"] + 1} (original slot alignment): '
                             + " · ".join(_citation_links(check)) + '. No removal established by this finding.</p>')
            if check["after_basis"] == "single_evidence":
                parts.append(
                    "<p>Follow-up grouping not in scope: one source item remains; no model score.</p>"
                )
        followup = [
            c
            for c in audit.get("followup_checks", [])
            if any(_position(p) == key for p in c["positions"])
        ]
        for check in followup:
            if check["confirmation_label"] != "not_flagged":
                parts.append(
                    f"<p><strong>Follow-up blocker</strong> — {names[check['check']]}: {_score_text(check)}.</p>"
                )
        removed = [
            c
            for c in checks
            if c["after_basis"] == "citation_removed" and _position(c["positions"][0]) == key
        ]
        for check in removed:
            outcome = (
                "Removed"
                if topic["repair_status"] == "applied"
                else f"Proposed removal — {topic['repair_status']}"
            )
            causes = []
            if integrity:
                for action in integrity["actions"]:
                    if (
                        action["action"] == "remove_source"
                        and position in action["positions"]
                        and check["evidence_index"] in action["source_indexes"]
                    ):
                        causes.extend(action["reasons"])
            cause = (
                _reasons(list(dict.fromkeys(causes)))
                if causes
                else "Legacy removal cause unavailable"
            )
            parts.append(
                f"<p>{outcome}: source item {check['evidence_index'] + 1}; "
                + " · ".join(f"<del>{link}</del>" for link in _citation_links(check))
                + f" — {html.escape(cause)}.</p>"
            )
        if new is not None and (new["headline"] != old["headline"] or new["prose"] != old["prose"]):
            old_head, new_head = _word_diff(old["headline"], new["headline"])
            old_prose, new_prose = _word_diff(old["prose"], new["prose"])
            label = "published" if topic["repair_status"] == "applied" else "proposed"
            parts.append(
                "<details><summary>Prose differences — "
                + label
                + "</summary><h4>Original prose</h4>"
                f"<p><strong>{old_head}</strong></p><p>{old_prose}</p>"
                f"<h4>Changed prose — {topic['repair_status']} ({label})</h4>"
                f"<p><strong>{new_head}</strong></p><p>{new_prose}</p></details>"
            )
        parts.append("</section>")
    for stage, rows in (
        ("Initial review", checks),
        ("Follow-up review", audit.get("followup_checks")),
    ):
        if rows is None:
            parts.append("<p>No follow-up review ran.</p>")
            continue
        display_stage = ("Unpublished candidate follow-up" if stage == "Follow-up review"
                         and integrity is not None and integrity["decision"] not in APPLIED_DECISIONS else stage)
        parts.append(
            f'<h3>{display_stage} statistics</h3><div class="table-scroll" tabindex="0" '
            f'role="region" aria-label="{display_stage} statistics"><table>'
            f'<caption>{display_stage} question scope</caption>'
            '<thead><tr><th scope="col">Check category</th><th scope="col">Threshold</th>'
            '<th scope="col">Total checks</th>'
            '<th scope="col">Below threshold</th><th scope="col">Confirmed</th><th scope="col">Disputed</th>'
            '<th scope="col">Unconfirmed</th></tr></thead><tbody>'
        )
        for kind, label in categories:
            group = [c for c in rows if c["check"] == kind]
            threshold = (
                audit["citation_threshold"]
                if kind == "irrelevant_citation"
                else audit["threshold"]
            )
            if not group:
                field = "initial_review" if stage == "Initial review" else "followup_review"
                coverage = integrity.get(field) if integrity is not None else None
                status = coverage["status"] if coverage is not None else (
                    audit["status"] if stage == "Initial review" else audit["post_status"])
                scope = ("Not in scope — no questions in complete assessment" if status == "complete"
                         else "No results returned — scope unresolved")
                parts.append(f'<tr><th scope="row">{label}</th><td>{threshold:.2f}</td>'
                             f'<td colspan="5">{scope}</td></tr>')
                continue
            counts = "".join(
                f"<td>{sum(c['confirmation_label'] == state for c in group)}</td>"
                for state in ("not_flagged", "confirmed", "disputed", "unconfirmed")
            )
            parts.append(
                f'<tr><th scope="row">{label}</th><td>{threshold:.2f}</td><td>{len(group)}</td>{counts}</tr>'
            )
        parts.append("</tbody></table></div>")
    parts.append(
        "<p>Initial coverage: "
        + html.escape(audit["status"])
        + f"; {len(checks)} of {audit['planned_checks']} questions. "
        f"Omitted pairs: {audit['omitted_duplicate_pairs']}; oversized checks: {audit['skipped_oversized_checks']}. "
        f"Judge: {html.escape(audit['model'])}. Aggregate reported cost: ${audit['reported_cost_usd']:.4f}; "
        f"unknown-cost calls: {audit['unknown_cost_calls']}.</p>"
    )
    parts.append(
        "<details><summary>Definitions and review limits</summary><p>"
        "Higher probabilities indicate more likely problems; "
        "scores at or above the category threshold are flagged. Confirmed means an isolated question also crossed "
        "the threshold; disputed means it did not; unconfirmed means confirmation is unavailable. Partial review "
        "leaves scope unresolved. Complete review covers all declared questions and required confirmations. "
        "Checks assess frozen excerpts only. Applied changes reached publication; candidates and rejected changes "
        "are proposals. Removed evidence and singleton grouping have no invented follow-up score."
        "</p></details></section>"
    )
    return "\n".join(parts)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _publish_audit_manifests(
    corpora_dir: Path | None,
    output_dir: Path,
    newest_entry_date: date | None,
) -> frozenset[str]:
    """Publish text-free manifests derived from validated private corpora.

    Raw corpora never enter the site output. Each input must be a schema-valid
    corpus whose report date matches its canonical filename. Dates outside the 14-day window ending at
    the newest history entry are pruned.
    """
    raw_corpora_out = output_dir / "corpora"
    if raw_corpora_out.exists() or raw_corpora_out.is_symlink():
        _remove_path(raw_corpora_out)
    manifests_out = output_dir / "manifests"
    if manifests_out.exists() or manifests_out.is_symlink():
        _remove_path(manifests_out)
    if newest_entry_date is None or corpora_dir is None:
        return frozenset()

    oldest_kept = newest_entry_date - timedelta(days=13)
    survivors: dict[str, dict[str, Any]] = {}
    for corpus in sorted(corpora_dir.glob("*.json")):
        if not corpus.is_file():
            continue
        try:
            day = date.fromisoformat(corpus.stem)
        except ValueError:
            continue
        slug = day.isoformat()
        if (
            corpus.stem != slug
            or day < oldest_kept
            or day > newest_entry_date
        ):
            continue
        raw = corpus.read_bytes()
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if (
            corpus_schema.validate_corpus(payload)
            or payload.get("report_date") != slug
        ):
            continue
        try:
            survivors[slug] = build_audit_manifest(payload, raw)
        except (AssertionError, KeyError, TypeError, ValueError):
            # A historical corpus can satisfy its storage schema yet be
            # unusable by a newer projection. Isolate that date so one bad
            # retained input cannot suppress the rest of the Pages build.
            continue
    if not survivors:
        return frozenset()
    manifests_out.mkdir(parents=True, exist_ok=True)
    for slug, manifest in survivors.items():
        (manifests_out / f"{slug}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return frozenset(survivors)


def build_site(
    briefings_dir: Path,
    output_dir: Path,
    prior_history: Path | None = None,
    replace_existing: bool = False,
    corpora_dir: Path | None = None,
    *,
    allow_empty_history: bool = False,
    prior_metrics: Path | None = None,
    allow_empty_metrics: bool = False,
) -> None:
    """Render ready briefings and review-required previews from validated inputs."""
    # The never-silently-truncate-the-archive invariant lives here, on the
    # function that owns archive construction, so every caller (not only the
    # CLI) must opt in before building without prior history.
    if prior_history is None and not allow_empty_history:
        raise ValueError(
            "no prior_history was given; pass allow_empty_history=True to build "
            "without one intentionally, otherwise this silently truncates the "
            "published archive")
    # The metrics ledger keeps every recorded date, so losing it loses more
    # than a week; starting a new one is its own explicit opt-in. Recovering
    # history with allow_empty_history must never also discard the ledger.
    if prior_metrics is None and not allow_empty_metrics:
        raise ValueError(
            "no prior_metrics was given; pass allow_empty_metrics=True to start the "
            "ledger from this build's history intentionally, otherwise this silently "
            "truncates the published metrics ledger")
    if not briefings_dir.is_dir():
        raise ValueError(f"briefings directory does not exist: {briefings_dir}")
    prior_rows = (
        site_metrics.parse_ledger(json.loads(prior_metrics.read_text(encoding="utf-8")))
        if prior_metrics is not None else []
    )
    replaced: set[str] = set()
    by_date: dict[str, BriefingEntry] = {}
    for entry in _load_history(prior_history) if prior_history is not None else []:
        prior = by_date.get(entry.slug)
        prior_rank = PUBLICATION_RANK.get(prior.disposition, 0) if prior is not None else -1
        if PUBLICATION_RANK.get(entry.disposition, 0) >= prior_rank:
            by_date[entry.slug] = entry
    for sidecar in briefings_dir.glob("*.json"):
        entry = _entry_from_sidecar(sidecar)
        prior = by_date.get(entry.slug)
        prior_rank = PUBLICATION_RANK.get(prior.disposition, 0) if prior is not None else -1
        entry_rank = PUBLICATION_RANK.get(entry.disposition, 0)
        replace_page = replace_existing and entry.disposition in PAGE_DISPOSITIONS
        if replace_page or entry_rank >= prior_rank:
            by_date[entry.slug] = entry
            if replace_page:
                replaced.add(entry.slug)
    entries = sorted(by_date.values(), key=lambda entry: entry.day, reverse=True)
    # The ledger merges every entry before history truncation.
    ledger = site_metrics.merge_ledger(
        prior_rows,
        [_metrics_row(entry) for entry in entries],
        rank=PUBLICATION_RANK,
        replaced=frozenset(replaced),
    )
    # Fail this build, before anything is written, rather than publish a
    # ledger that the next build's parse_ledger would refuse.
    metrics_payload = site_metrics.ledger_payload(ledger)
    site_metrics.parse_ledger(json.loads(json.dumps(metrics_payload)))
    entries = entries[:7]

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_dates = _publish_audit_manifests(
        corpora_dir,
        output_dir,
        entries[0].day if entries else None,
    )
    for published_name, source_name in SITE_ASSETS.items():
        (output_dir / published_name).write_bytes((ASSET_SOURCE_DIR / source_name).read_bytes())
    for stale_page in output_dir.glob("*.html"):
        stale_page.unlink()
    reports_dir = output_dir / "reports"
    if reports_dir.is_dir():
        for pattern in ("*.html", "*.json"):
            for stale_report in reports_dir.glob(pattern):
                stale_report.unlink()
    reports_dir.mkdir(exist_ok=True)
    (output_dir / "index.html").write_text(_render_index(entries), encoding="utf-8")
    (output_dir / "history.json").write_text(
        json.dumps(_history_payload(entries), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output_dir / "metrics.json").write_text(
        json.dumps(metrics_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (output_dir / "metrics.html").write_text(
        _document("Operational metrics", site_metrics.render_metrics_body(ledger)),
        encoding="utf-8",
    )
    for entry in entries[1:]:
        (output_dir / f"{entry.slug}.html").write_text(
            _render_briefing(entry, entries),
            encoding="utf-8",
        )
    for entry in entries:
        (reports_dir / f"{entry.slug}.html").write_text(
            _render_report(entry, entries, manifest_dates),
            encoding="utf-8",
        )
        record = _day_record_payload(entry)
        # Fail before writing rather than publish a record parse_day_record refuses.
        parse_day_record(json.loads(json.dumps(record)), source=f"day record {entry.slug}")
        (reports_dir / f"{entry.slug}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("briefings_dir", type=Path)
    parser.add_argument("output_dir", type=Path)
    history_source = parser.add_mutually_exclusive_group(required=True)
    history_source.add_argument(
        "--prior-history",
        type=Path,
        help="validated history.json downloaded from the previously deployed site",
    )
    history_source.add_argument(
        "--allow-empty-history",
        action="store_true",
        help=(
            "build without --prior-history intentionally; required when no "
            "history is passed, so a failed history download (which also leaves "
            "--prior-history unset) cannot silently publish a truncated archive"
        ),
    )
    metrics_source = parser.add_mutually_exclusive_group()
    metrics_source.add_argument(
        "--prior-metrics",
        type=Path,
        help="validated metrics.json downloaded from the previously deployed site",
    )
    metrics_source.add_argument(
        "--allow-empty-metrics",
        action="store_true",
        help=(
            "start the metrics ledger from this build's history intentionally; "
            "required when --prior-metrics is absent, even with --allow-empty-history"
        ),
    )
    parser.add_argument(
        "--replace-existing",
        action="store_true",
        help="replace prior-history pages for publishable dates present in briefings_dir",
    )
    parser.add_argument(
        "--corpora-dir",
        type=Path,
        help=(
            "private directory of per-day corpus JSON files from which to publish "
            "text-free manifests under site/manifests"
        ),
    )
    args = parser.parse_args()
    try:
        build_site(
            args.briefings_dir,
            args.output_dir,
            args.prior_history,
            args.replace_existing,
            args.corpora_dir,
            allow_empty_history=args.allow_empty_history,
            prior_metrics=args.prior_metrics,
            allow_empty_metrics=args.allow_empty_metrics,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
