"""Structured briefing contract, deterministic validation, and rendering."""

from __future__ import annotations

import copy
import html
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

import briefing_config
import corpus_schema
import eval_briefing
from agent_runner.outcomes import Outcome, classify_outcome, finding_domain


class OutputFinding(NamedTuple):
    level: str
    check: str
    message: str


@dataclass(frozen=True)
class CitationDestination:
    kind: str
    url: str


@dataclass(frozen=True)
class Citation:
    ref: str
    item_ref: str
    category: str
    article_url: str
    discussion_url: str | None

    def destinations(self) -> tuple[CitationDestination, ...]:
        destinations = [CitationDestination("article", self.article_url)]
        if self.discussion_url:
            destinations.append(CitationDestination("discussion", self.discussion_url))
        return tuple(destinations)

    @property
    def story_key(self) -> str:
        """The canonical article destination: the checker's identity for one story.

        The fetcher removes duplicates within one category only, so one article
        retained by two categories carries two handles. ``eval_briefing``
        identifies a story by canonical URL, never by handle, so the runner
        tracks reuse the same way: a handle is not an identity.
        """
        return corpus_schema.canonicalize_url(self.article_url)

    def story_keys(self) -> frozenset[str]:
        """Every canonical destination the renderer prints for this item.

        ``check_no_repeated_topics`` and ``check_no_double_listing`` fire on any
        link two entries share, including a Hacker News discussion link, so two
        handles collide when any of their destinations coincide.
        """
        return frozenset(
            corpus_schema.canonicalize_url(destination.url)
            for destination in self.destinations()
        )


@dataclass(frozen=True)
class ModelCorpus:
    document: dict[str, Any]
    citations: dict[str, Citation]


DESTINATION_REDACTION = "[destination omitted; use citation refs]"
OPAQUE_REFERENCE_REDACTION = "[opaque reference omitted]"
MODEL_EXCLUDED_ITEM_FIELDS = frozenset({"url", "discussion", "points", "comments"})
OPAQUE_REFERENCE = re.compile(r"\b(?:citation|item)_\d+\b", re.IGNORECASE)
ITEM_REFERENCE = re.compile(r"\bitem_\d+\b", re.IGNORECASE)


def _decode_text(value: str) -> str:
    """Resolve HTML character references and CommonMark backslash escapes to a fixed point."""
    decoded = value
    while True:
        decoded_once = eval_briefing.remove_backslash_escapes(html.unescape(decoded))
        if decoded_once == decoded:
            return decoded
        decoded = decoded_once


def _redact_text_destinations(value: str) -> str:
    decoded = _decode_text(value)
    spellings = eval_briefing.url_spellings(decoded)
    if not spellings:
        return value

    redacted = decoded
    for start, _end, spelling, _absolute in reversed(spellings):
        redacted = redacted[:start] + DESTINATION_REDACTION + redacted[start + len(spelling):]
    return redacted


def _redact_strings(value: Any, text: Callable[[str], str], key_error: str | None) -> Any:
    """Apply ``text`` to every nested string.

    With ``key_error``, a string dictionary key that ``text`` would change raises
    ``ValueError(key_error)``. Without it, keys are redacted and de-duplicated so
    a quarantine preview can still show a malformed candidate.
    """
    if isinstance(value, str):
        return text(value)
    if isinstance(value, list):
        return [_redact_strings(item, text, key_error) for item in value]
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            rendered_key = key
            if key_error is None:
                rendered_key = text(key) if isinstance(key, str) else str(key)
                if rendered_key in redacted:
                    rendered_key = f"{rendered_key} [duplicate key {index}]"
            elif isinstance(key, str) and text(key) != key:
                raise ValueError(key_error)
            redacted[rendered_key] = _redact_strings(item, text, key_error)
        return redacted
    return value


def redact_destinations(value: Any) -> Any:
    """Recursively remove every model-visible web destination spelling."""
    return _redact_strings(
        value,
        _redact_text_destinations,
        "model input contains a destination-bearing dictionary key",
    )


def redecode_redacted_text(value: Any) -> Any:
    """Re-decode recorded strings that already carry the destination marker.

    ``_redact_text_destinations`` returns decoded text only for a string in
    which it masks a destination; every other string comes back as written.
    Before f4aea95 (#291) that decoding resolved HTML character references
    alone, so evidence recorded by earlier runs keeps CommonMark backslash
    escapes inside its masked strings that the current decoder removes. This
    applies the current decoder to the strings that contain
    ``DESTINATION_REDACTION`` and leaves every other string, and every key, as
    recorded. It masks nothing, so a destination spelling that the projection
    would redact still cannot be made to match it. Only ``load_verified_run``
    uses this; the production projection path does not.
    """
    def redecode(text: str) -> str:
        return _decode_text(text) if DESTINATION_REDACTION in text else text

    return _redact_strings(value, redecode, "recorded evidence contains an escaped dictionary key")


def redact_opaque_references(value: Any, *, include_citations: bool) -> Any:
    """Remove opaque handles before feeding rejected output back to a model.

    Selection corrections still need the selectable ``citation_`` plus digits
    handles from the prior selection. Internal ``item_`` plus digits references
    are never model inputs. Prose corrections receive neither spelling because
    both are forbidden in model-authored prose.
    """
    pattern = OPAQUE_REFERENCE if include_citations else ITEM_REFERENCE
    return _redact_strings(
        value,
        lambda text: pattern.sub(OPAQUE_REFERENCE_REDACTION, text),
        "model input contains an opaque-reference-bearing dictionary key",
    )


def _opaque_reference_tokens(value: str) -> list[str]:
    return sorted(set(OPAQUE_REFERENCE.findall(value)), key=str.lower)


def redact_preview_value(value: Any) -> Any:
    """Redact destinations even in malformed dictionary keys for quarantine artifacts."""
    return _redact_strings(value, _redact_text_destinations, None)


def project_corpus(corpus: dict[str, Any]) -> ModelCorpus:
    """Replace mutable/source-owned fields with code-owned citation references.

    Hacker News engagement remains in the raw corpus for fetch admission and
    audit, but points and comment counts are mutable snapshots that should not
    become briefing claims.
    """
    corpus_version = corpus_schema.corpus_version(corpus)
    if not corpus_schema.is_readable(corpus):
        raise ValueError("corpus has no readable current schema version")
    projected_categories: dict[str, list[dict[str, Any]]] = {}
    citations: dict[str, Citation] = {}
    item_number = 0
    for category, items in corpus["categories"].items():
        projected_items: list[dict[str, Any]] = []
        for item in items:
            item_number += 1
            item_ref = f"item_{item_number:04d}"
            ref = f"citation_{item_number:04d}"
            projected = {
                key: redact_destinations(value)
                for key, value in item.items()
                if key not in MODEL_EXCLUDED_ITEM_FIELDS
            }
            article_url = item.get("url")
            discussion_url = item.get("discussion")
            if not isinstance(article_url, str) or not article_url:
                raise ValueError(f"{item_ref} has no citable article URL")
            if not isinstance(discussion_url, str) or not discussion_url:
                discussion_url = None
            citations[ref] = Citation(
                ref=ref,
                item_ref=item_ref,
                category=category,
                article_url=article_url,
                discussion_url=discussion_url,
            )
            # The model sees one selectable handle per evidence item. Internal
            # item identifiers and destination multiplicity stay code-owned.
            projected["citation_ref"] = ref
            projected_items.append(projected)
        projected_categories[category] = projected_items
    document = redact_destinations({
        "schema_version": corpus_version,
        "generated_at": corpus["generated_at"],
        "cutoff": corpus["cutoff"],
        "window_hours": corpus["window_hours"],
        "categories": projected_categories,
    })
    if not isinstance(document, dict):
        raise AssertionError("projected model corpus must be an object")
    visible_refs = [
        item.get("citation_ref")
        for items in document["categories"].values()
        for item in items
    ]
    if visible_refs != list(citations):
        raise AssertionError(
            "model-visible citation handles must be consecutive and item-aligned"
        )
    if len(citations) != item_number:
        raise AssertionError(
            "model-visible citation handle count must equal retained corpus item count"
        )
    return ModelCorpus(document=document, citations=citations)


def project_selected_evidence(
    selection: dict[str, Any],
    projected: ModelCorpus,
) -> dict[str, Any]:
    """Project only frozen, position-scoped evidence into the prose pass.

    Citation handles are intentionally absent. Array position is the binding
    between the frozen selection and the prose the second pass returns; code
    reattaches the corresponding references after generation.
    """
    items_by_ref = {
        item["citation_ref"]: {
            key: copy.deepcopy(value)
            for key, value in item.items()
            if key != "citation_ref"
        }
        for items in projected.document["categories"].values()
        for item in items
    }

    def selected_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {"evidence": [items_by_ref[ref] for ref in entry["citation_refs"]]}
            for entry in entries
        ]

    document = {
        "schema_version": 1,
        "sections": {
            name: {"topics": selected_entries(section["topics"])}
            for name, section in selection["sections"].items()
        },
        "excluded_topics": {
            name: selected_entries(entries)
            for name, entries in selection["excluded_topics"].items()
        },
    }
    redacted = redact_opaque_references(
        redact_destinations(document),
        include_citations=True,
    )
    if not isinstance(redacted, dict):
        raise AssertionError("selected evidence projection must be an object")
    return redacted


def _text_property(max_length: int) -> dict[str, Any]:
    return {
        "type": "string",
        "description": f"A non-empty string of at most {max_length} characters.",
        "minLength": 1,
        "maxLength": max_length,
    }


def _citation_refs(eligible_refs: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Describe one topic's citation references.

    ``maxItems`` carries the bound that ``uniqueItems`` used to imply. Paired
    with the ``enum``, distinctness alone capped the array at the size of the
    eligible set. Providers whose grammar backends cannot compile
    ``uniqueItems`` receive the schema with that keyword removed
    (``_unique_items`` in providers.py), and without an explicit maximum the
    grammar then admits an unbounded run of repeated references, which can run
    until the response truncates. ``maxItems`` is implemented by every backend,
    so the bound survives the strip and the array still cannot outrun its
    eligible set. Note this bounds length only: models emit long ref arrays on
    this path regardless of the keyword, and cross-topic item reuse is caught separately by
    ``duplicate_item``, which ``uniqueItems`` never governed.
    """
    schema: dict[str, Any] = {
        "type": "array",
        "description": (
            "One distinct, eligible citation reference per selected corpus item. "
            "The renderer adds code-owned companion destinations, including Hacker "
            "News discussion links."
        ),
        "items": {"type": "string"},
        "minItems": 1,
        "uniqueItems": True,
    }
    if eligible_refs:
        schema["items"]["enum"] = list(eligible_refs)
        schema["maxItems"] = len(eligible_refs)
    return schema


def _worst_case_pool_demand(
    section: briefing_config.BriefingSection,
    config: briefing_config.BriefingConfig,
) -> int:
    """Upper bound on the items other selections can take from this section's pool.

    An item belongs to one category, so only sections whose categories overlap
    this one's can cite it. Each of those can consume up to ``target_stories``
    items as topics, and each accountable one other than this section may be
    asked for at least one exclusion of its own. Anything above that bound is
    guaranteed to remain available for this section's exclusion log.
    """
    categories = set(section.corpus_categories)
    overlapping = [
        other for other in config.sections
        if categories & set(other.corpus_categories)
    ]
    return sum(other.target_stories for other in overlapping) + sum(
        1 for other in overlapping
        if other.name != section.name and other.excluded_stories
    )


def _array_schema(
    description: str,
    items: dict[str, Any],
    minimum: int,
    maximum: int,
) -> dict[str, Any]:
    return {
        "type": "array",
        "description": description,
        "items": items,
        "minItems": minimum,
        "maxItems": maximum,
    }


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _schema_envelope(
    config: briefing_config.BriefingConfig,
    topics: dict[str, dict[str, Any]],
    excluded: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Wrap per-section topic arrays and accountable exclusion arrays in the root."""
    return _object_schema(
        {
            "schema_version": {"type": "integer", "minimum": 1, "maximum": 1},
            "sections": _object_schema(
                {
                    section.name: _object_schema({"topics": topics[section.name]}, ["topics"])
                    for section in config.sections
                },
                [section.name for section in config.sections],
            ),
            "excluded_topics": _object_schema(excluded, list(excluded)),
        },
        ["schema_version", "sections", "excluded_topics"],
    )


def build_selection_schema(
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> dict[str, Any]:
    """Build the first-pass schema, which contains evidence choices only."""
    topics: dict[str, dict[str, Any]] = {}
    excluded: dict[str, dict[str, Any]] = {}
    for section in config.sections:
        eligible_refs = tuple(
            ref
            for ref, citation in citations.items()
            if citation.category in section.corpus_categories
        )
        selection = _object_schema(
            {"citation_refs": _citation_refs(eligible_refs)}, ["citation_refs"]
        )
        topics[section.name] = _array_schema(
            f"At most {section.target_stories} evidence selections.",
            selection,
            0,
            section.target_stories,
        )
        if section.excluded_stories:
            excluded[section.name] = _array_schema(
                f"At most {section.excluded_stories} excluded evidence "
                "selections, most significant first; entry 0 is promoted "
                "into topics if this section is under its target.",
                selection,
                # A cooperative-sampler nudge only: the eligible set here is not
                # narrowed by what the model puts in "topics", so this cannot
                # guarantee a non-empty log, and it must never demand an
                # exclusion the pool cannot supply. The schema asks for one
                # only when this section's pool survives the worst case:
                # every section sharing a category fills its topics from this
                # pool and, if accountable, logs one exclusion of its own.
                # Otherwise a correct, fully reported selection would be
                # forced into a duplicate_item failure. check_exclusion_log
                # (mirrored in _check_exclusion_log_selection) remains the
                # actual guarantee.
                1 if len(eligible_refs) > _worst_case_pool_demand(section, config) else 0,
                section.excluded_stories,
            )
    return _schema_envelope(config, topics, excluded)


def build_prose_schema(
    config: briefing_config.BriefingConfig,
    selection: dict[str, Any],
) -> dict[str, Any]:
    """Build the second-pass schema with no model-writable citation fields."""
    topics: dict[str, dict[str, Any]] = {}
    excluded: dict[str, dict[str, Any]] = {}
    for section in config.sections:
        topic_count = len(selection["sections"][section.name]["topics"])
        topics[section.name] = _array_schema(
            f"Exactly {topic_count} prose entries, in frozen evidence order.",
            _object_schema(
                {"headline": _text_property(300), "summary": _text_property(1_500)},
                ["headline", "summary"],
            ),
            topic_count,
            topic_count,
        )
        if section.excluded_stories:
            excluded_count = len(selection["excluded_topics"][section.name])
            excluded[section.name] = _array_schema(
                f"Exactly {excluded_count} exclusion explanations, in frozen evidence order.",
                _object_schema(
                    {"headline": _text_property(300), "reason": _text_property(600)},
                    ["headline", "reason"],
                ),
                excluded_count,
                excluded_count,
            )
    return _schema_envelope(config, topics, excluded)


# Separates source texts inside a code-substituted excerpt. A visible mark keeps
# two headlines from reading as one sentence without adding words to the quote.
EXCERPT_SEPARATOR = " · "


def corpus_excerpts(corpus: dict[str, Any]) -> dict[str, str]:
    """Canonical URL -> the item's title and summary as reader-facing text.

    ``eval_briefing.corpus_evidence`` joins the same fields with a space for
    matching. An excerpt is published, so the two fields need a visible break.
    When several items share a URL, the one with the most text is quoted.
    """
    excerpts: dict[str, str] = {}
    for url, items in eval_briefing.corpus_items_by_url(corpus).items():
        candidates = []
        for item in items:
            fields = [" ".join((item.get(key) or "").split()) for key in ("title", "summary")]
            candidates.append(
                EXCERPT_SEPARATOR.join(dict.fromkeys(field for field in fields if field)))
        if excerpt := max(candidates, key=len):
            excerpts[url] = excerpt
    return excerpts


REPAIRABLE_CHECKS = frozenset({
    "category_ineligible_ref",
    "claim_exceeds_evidence",
    "duplicate_citation_ref",
    "duplicate_item",
    "structured_item_limit",
})


def repair_structural_output(
    output: Any,
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
    evidence: dict[str, str] | None = None,
    excerpts: dict[str, str] | None = None,
) -> tuple[Any, list[dict[str, str]]]:
    """Remove unsafe structural selections from a model's selection output.

    The stages run this before correction, so a correction is requested only
    for findings it cannot repair, and again after corrections are exhausted.

    Included stories have priority over every accountability-log entry. An entry
    with any ineligible or already-used item is dropped as a whole so its prose
    cannot remain after its evidence is removed. Exact repeated refs inside one
    otherwise-valid entry are safely deduplicated. Sections that exceed their
    configured maximum have their trailing entries trimmed, but never an entry
    preserved for rejection. Unknown evidence remains a rejection rather than
    being normalized away.

    When ``evidence`` (canonical URL -> corpus excerpt, from
    ``eval_briefing.corpus_evidence``) is provided, a final pass swaps any
    included summary that exceeds the claim/evidence ratio for its own
    deduplicated cited excerpt, so ``claim_exceeds_evidence`` cannot re-fire.
    ``excerpts`` (from ``corpus_excerpts``) supplies the published text of each
    source; without it the evidence text is used. The ratio always measures
    ``evidence``, as the checker does.
    An excerpt containing a destination or opaque reference token is not safe
    to place in model-authored prose and is therefore left untouched.
    """
    repaired = copy.deepcopy(output)
    actions: list[dict[str, str]] = []
    if not isinstance(repaired, dict):
        return repaired, actions

    sections_value = repaired.get("sections")
    excluded_value = repaired.get("excluded_topics")
    sections = sections_value if isinstance(sections_value, dict) else {}
    excluded_topics = excluded_value if isinstance(excluded_value, dict) else {}
    used_items: dict[str, str] = {}

    def repair_entries(
        entries: Any,
        *,
        section: briefing_config.BriefingSection,
        excluded: bool,
    ) -> None:
        if not isinstance(entries, list):
            return
        label = "excluded_topics" if excluded else "topics"
        maximum = section.excluded_stories if excluded else section.target_stories
        eligible_categories = set(section.corpus_categories)
        kept: list[Any] = []
        # Parallel to ``kept``: the path each surviving entry occupied and the
        # story keys it registered in ``used_items`` (empty when it registered
        # none). Over-limit truncation uses this to un-register the stories of
        # any trailing entry it drops, so a trimmed entry never blocks a later
        # legitimate use of its story.
        kept_meta: list[tuple[str, set[str]]] = []
        for index, entry in enumerate(entries):
            path = f"{label}.{section.name}[{index}]"
            if not isinstance(entry, dict) or not isinstance(entry.get("citation_refs"), list):
                kept.append(entry)
                kept_meta.append((path, set()))
                continue
            refs = entry["citation_refs"]
            if not refs:
                kept.append(entry)
                kept_meta.append((path, set()))
                continue

            unique_refs: list[str] = []
            seen_refs: set[str] = set()
            invalid_reasons: list[str] = []
            story_keys: set[str] = set()
            has_unknown_ref = False
            for ref in refs:
                if not isinstance(ref, str) or ref not in citations:
                    has_unknown_ref = True
                    continue
                if ref in seen_refs:
                    continue
                seen_refs.add(ref)
                unique_refs.append(ref)
                citation = citations[ref]
                if citation.category not in eligible_categories:
                    invalid_reasons.append(
                        f"{ref} is from ineligible category {citation.category}"
                    )
                prior = sorted({
                    used_items[key] for key in citation.story_keys() if key in used_items
                })
                if prior:
                    invalid_reasons.append(
                        f"{citation.item_ref} is a story already used by {', '.join(prior)}"
                    )
                story_keys |= citation.story_keys()

            # Unknown evidence is an evidence-boundary violation, not an
            # editorial placement error. Preserve it for rejection and review.
            if has_unknown_ref:
                kept.append(entry)
                kept_meta.append((path, set()))
                continue

            if invalid_reasons:
                actions.append({
                    "action": "drop_entry",
                    "path": path,
                    "reason": "; ".join(invalid_reasons),
                })
                continue

            if len(unique_refs) != len(refs):
                entry["citation_refs"] = unique_refs
                actions.append({
                    "action": "deduplicate_refs",
                    "path": path,
                    "reason": "removed repeated citation references",
                })
            kept.append(entry)
            kept_meta.append((path, story_keys))
            for key in story_keys:
                used_items[key] = path

        # Editorial over-fill: drop trailing entries beyond the section maximum
        # so a repaired output re-validates without ``structured_item_limit``.
        # Entries preserved for rejection (unknown evidence or malformed
        # shapes, tracked with empty item metadata) are never dropped: repair
        # must not normalize away an evidence-boundary or contract violation,
        # so with such an entry in the tail the over-limit finding persists and
        # the run stays quarantined.
        if len(kept) > maximum:
            dropped_indices = [
                index for index in range(maximum, len(kept)) if kept_meta[index][1]
            ]
            for index in dropped_indices:
                dropped_path, dropped_keys = kept_meta[index]
                for key in dropped_keys:
                    if used_items.get(key) == dropped_path:
                        del used_items[key]
                actions.append({
                    "action": "drop_entry",
                    "path": dropped_path,
                    "reason": f"section exceeds maximum of {maximum} entries",
                })
            for index in reversed(dropped_indices):
                del kept[index]
                del kept_meta[index]
        entries[:] = kept

    # Included stories outrank exclusions regardless of configured section order.
    for section in config.sections:
        section_value = sections.get(section.name)
        if isinstance(section_value, dict):
            repair_entries(section_value.get("topics"), section=section, excluded=False)
    for section in config.sections:
        if section.excluded_stories:
            repair_entries(
                excluded_topics.get(section.name),
                section=section,
                excluded=True,
            )

    # After the drop/trim passes, indices are final and match the renderer's
    # anchor paths. The check never fires for excluded entries, so the swap
    # pass covers included topics only.
    def _swap_oversized_summaries(evidence: dict[str, str]) -> None:
        for section in config.sections:
            section_value = sections.get(section.name)
            if not isinstance(section_value, dict):
                continue
            topics = section_value.get("topics")
            if not isinstance(topics, list):
                continue
            for index, entry in enumerate(topics):
                if not isinstance(entry, dict):
                    continue
                refs = entry.get("citation_refs")
                summary = entry.get("summary")
                if not isinstance(refs, list) or not isinstance(summary, str):
                    continue
                if any(not isinstance(ref, str) or ref not in citations
                       for ref in refs):
                    continue  # evidence-boundary violation: preserve for review
                # The first URL for each distinct evidence text. The excerpt uses
                # the same URLs, so it cannot repeat text the ratio counted once.
                cited: dict[str, str] = {}
                for citation in _complete_item_citations(refs, citations):
                    url = corpus_schema.canonicalize_url(citation.url)
                    if evidence.get(url):
                        cited.setdefault(evidence[url], url)
                cited = {text: cited[text] for text in eval_briefing.distinct_texts(cited)}
                support = " ".join(cited).strip()
                if not support:
                    continue
                if len(summary) <= eval_briefing.CLAIM_EVIDENCE_RATIO * len(support):
                    continue
                # Collapse whitespace so a multi-line blurb cannot break the
                # one-line topic grammar.
                published = excerpts if excerpts is not None else evidence
                excerpt = EXCERPT_SEPARATOR.join(dict.fromkeys(
                    " ".join(published[url].split())
                    for url in cited.values() if published.get(url)
                ))
                if not excerpt:
                    continue
                # Feed blurbs can carry URLs or opaque-reference spellings;
                # swapping either into a summary would trade a repairable WARN
                # for a non-repairable prose ERROR. Fail closed and preserve
                # the entry for review. These are the same detectors as
                # ``_text`` below.
                if (
                    eval_briefing.output_urls(excerpt)
                    or _opaque_reference_tokens(excerpt)
                ):
                    continue
                entry["summary"] = excerpt
                actions.append({
                    "action": "replace_summary_with_excerpt",
                    "path": f"topics.{section.name}[{index}]",
                    "reason": (
                        f"summary of {len(summary)} characters exceeded "
                        f"{len(support)} characters of cited evidence; "
                        "replaced with the deduplicated source excerpt"),
                })

    if evidence:
        _swap_oversized_summaries(evidence)
    return repaired, actions


PROMOTION_ACTION = "promote_excluded_entry"
EXCERPT_ACTION = "replace_summary_with_excerpt"
# The actions the renderer labels on a topic. A replay inherits only these:
# an entry drop or reference dedupe describes a slot the original no longer
# has, so it has nothing to say about the candidate a replay rebuilds.
RENDERED_ACTIONS = frozenset({PROMOTION_ACTION, EXCERPT_ACTION})
PROMOTION_TAG = "promoted from the accountability log"


def empty_section_findings(
    selection: dict[str, Any],
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> list[OutputFinding]:
    """Reject a section left empty while eligible evidence went unreported.

    Only reported topics consume an item. An accountability-log entry is
    evidence that coverage was available and passed over, so counting it as
    used would let a model empty a section and escape this finding by logging
    everything it declined to report.

    Production (``agent_runner.runner``) and the evaluator's production-parity
    path both call this, so the evaluator scores a selection exactly as
    production would accept or reject it.
    """
    used_keys = {
        key
        for section_value in selection["sections"].values()
        for entry in section_value["topics"]
        for ref in entry["citation_refs"]
        for key in citations[ref].story_keys()
    }
    findings: list[OutputFinding] = []
    for section in config.sections:
        if selection["sections"][section.name]["topics"]:
            continue
        unused_eligible = {
            citation.story_key
            for citation in citations.values()
            if citation.category in section.corpus_categories
            and citation.story_key not in used_keys
        }
        if unused_eligible:
            findings.append(OutputFinding(
                "ERROR",
                "slots_underfilled",
                f"{section.name}: 0 topics, expected {section.target_stories}; "
                f"{len(unused_eligible)} unused eligible corpus item(s) remain",
            ))
    return findings


def promote_excluded_to_underfilled(
    selection: Any,
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> tuple[Any, list[dict[str, str]]]:
    """Fill reserved slots from the accountability log before evidence freezes.

    ``target_stories`` is a slot the corpus is expected to fill. When a section
    reports fewer topics than that while its own exclusion log still holds
    eligible, unreported items, the shortfall is not a thin corpus: it is
    material the model ranked and then left on the floor. Deterministic code
    cannot judge significance, so it does not reorder anything; it takes the
    model's own ordering at face value and promotes from the front of the log
    until the section is full or the log is exhausted.

    Promotion runs before the prose pass, so a promoted entry is written up as
    an ordinary topic rather than carrying its rejection reason forward. It also
    runs only on a selection that already passed ``validate_selection``, which
    guarantees every entry cites known, category-eligible refs and that no item
    appears twice. Moving an entry between two arrays of one validated selection
    therefore cannot create a duplicate or an ineligible citation; the
    per-entry check below is a defence against a caller that skips validation,
    not a repair of one that ran.
    """
    promoted = copy.deepcopy(selection)
    actions: list[dict[str, str]] = []
    if not isinstance(promoted, dict):
        return promoted, actions

    sections_value = promoted.get("sections")
    excluded_value = promoted.get("excluded_topics")
    if not isinstance(sections_value, dict) or not isinstance(excluded_value, dict):
        return promoted, actions

    def promotable(entry: Any, eligible_categories: set[str]) -> bool:
        """Whether an entry's evidence can stand as a reported topic."""
        if not isinstance(entry, dict):
            return False
        refs = entry.get("citation_refs")
        if not isinstance(refs, list) or not refs:
            return False
        return all(
            isinstance(ref, str)
            and ref in citations
            and citations[ref].category in eligible_categories
            for ref in refs
        )

    for section in config.sections:
        section_value = sections_value.get(section.name)
        if not isinstance(section_value, dict):
            continue
        topics = section_value.get("topics")
        log = excluded_value.get(section.name)
        if not isinstance(topics, list) or not isinstance(log, list):
            continue
        eligible_categories = set(section.corpus_categories)
        reported = len(topics)
        index = 0
        while len(topics) < section.target_stories and index < len(log):
            entry = log[index]
            if not promotable(entry, eligible_categories):
                index += 1
                continue
            # ``path`` names the destination, matching
            # ``replace_summary_with_excerpt``: it is the output position the
            # action changed, and the position the renderer tags. The origin
            # belongs in the reason, which is where the audit trail reads it.
            actions.append({
                "action": PROMOTION_ACTION,
                "path": f"topics.{section.name}[{len(topics)}]",
                "reason": (
                    f"promoted from excluded_topics.{section.name}[{index}]; "
                    f"{section.name} reported {reported} of "
                    f"{section.target_stories} topics while eligible unreported "
                    "evidence remained in its accountability log"
                ),
            })
            topics.append(log.pop(index))
    if not actions:
        return selection, []
    return promoted, actions


def _object_fields(
    value: Any,
    *,
    required: set[str],
    where: str,
    findings: list[OutputFinding],
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        findings.append(OutputFinding("ERROR", "structured_type", f"{where} must be an object"))
        return None
    unknown = sorted(set(value) - required)
    missing = sorted(required - set(value))
    if unknown:
        findings.append(OutputFinding(
            "ERROR", "structured_unknown_field", f"{where} has unknown fields: {', '.join(unknown)}"
        ))
    if missing:
        findings.append(OutputFinding(
            "ERROR", "structured_missing_field", f"{where} is missing fields: {', '.join(missing)}"
        ))
    return value


# The rendered topic and log lines are single-line Markdown; the checker reads
# only the first line, so prose that spans lines would hide text from it.
_VERTICAL_WHITESPACE = re.compile(r"[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _single_line(value: str) -> str:
    """Collapse all whitespace runs, including line breaks, to single spaces."""
    return " ".join(value.split())


def _text(
    value: Any,
    *,
    where: str,
    maximum: int,
    findings: list[OutputFinding],
) -> str | None:
    if not isinstance(value, str) or not value.strip():
        findings.append(OutputFinding("ERROR", "structured_text", f"{where} must be a non-empty string"))
        return None
    if _VERTICAL_WHITESPACE.search(value):
        findings.append(OutputFinding(
            "ERROR", "structured_text", f"{where} must be a single line with no line breaks"
        ))
    if len(value) > maximum:
        findings.append(OutputFinding(
            "ERROR", "structured_text_length", f"{where} exceeds {maximum} characters"
        ))
    if eval_briefing.output_urls(value):
        findings.append(OutputFinding(
            "ERROR", "freeform_url", f"{where} contains a web destination; use citation_refs only"
        ))
    opaque_refs = _opaque_reference_tokens(value)
    if opaque_refs:
        findings.append(OutputFinding(
            "ERROR",
            "opaque_reference_in_prose",
            f"{where} contains opaque reference token(s) "
            f"{', '.join(opaque_refs)}; use them only in citation_refs",
        ))
    return value


_CollectionHook = Callable[
    [briefing_config.BriefingSection, list[Any], bool, str, list[OutputFinding]],
    None,
]


_EntryCheck = Callable[[briefing_config.BriefingSection, Any, str, bool], None]


def _validate_structure(
    value: Any,
    config: briefing_config.BriefingConfig,
    findings: list[OutputFinding],
    *,
    prefix: str,
    collection_hook: _CollectionHook,
    check_entry: _EntryCheck,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Check the root envelope, then pass each entry to ``check_entry``.

    ``prefix`` names the candidate in finding paths: ``selection``, ``prose``,
    or empty for the completed output. Included stories outrank
    accountability-log entries globally, so every section's topics are walked
    before any exclusion and correction findings identify the exclusion to move.
    Returns the parsed ``sections`` and ``excluded_topics`` when both are objects.
    """
    dot = f"{prefix}." if prefix else ""
    root = _object_fields(
        value,
        required={"schema_version", "sections", "excluded_topics"},
        where=prefix or "output",
        findings=findings,
    )
    if root is None:
        return None
    if root.get("schema_version") != 1:
        findings.append(OutputFinding(
            "ERROR", "structured_schema_version", f"{dot}schema_version must be 1"
        ))
    sections = _object_fields(
        root.get("sections"),
        required={section.name for section in config.sections},
        where=f"{dot}sections",
        findings=findings,
    )
    accountable = {section.name for section in config.sections if section.excluded_stories}
    excluded_topics = _object_fields(
        root.get("excluded_topics"),
        required=accountable,
        where=f"{dot}excluded_topics",
        findings=findings,
    )
    if sections is None or excluded_topics is None:
        return None

    def walk(
        entries: Any,
        section: briefing_config.BriefingSection,
        excluded: bool,
        where: str,
    ) -> None:
        if not isinstance(entries, list):
            findings.append(OutputFinding(
                "ERROR", "structured_type", f"{where} must be an array"
            ))
            return
        collection_hook(section, entries, excluded, where, findings)
        for index, entry in enumerate(entries):
            check_entry(section, entry, f"{where}[{index}]", excluded)

    for section in config.sections:
        parsed_section = _object_fields(
            sections.get(section.name),
            required={"topics"},
            where=f"{dot}sections.{section.name}",
            findings=findings,
        )
        if parsed_section is not None:
            walk(parsed_section.get("topics"), section, False, f"{dot}topics.{section.name}")
    for section in config.sections:
        if section.excluded_stories:
            walk(
                excluded_topics.get(section.name),
                section,
                True,
                f"{dot}excluded_topics.{section.name}",
            )
    return sections, excluded_topics


def _prose_fields(excluded: bool) -> set[str]:
    return {"headline", "reason" if excluded else "summary"}


def _check_prose(
    parsed: dict[str, Any],
    entry_where: str,
    excluded: bool,
    findings: list[OutputFinding],
) -> None:
    _text(
        parsed.get("headline"),
        where=f"{entry_where}.headline",
        maximum=300,
        findings=findings,
    )
    prose_key = "reason" if excluded else "summary"
    _text(
        parsed.get(prose_key),
        where=f"{entry_where}.{prose_key}",
        maximum=600 if excluded else 1_500,
        findings=findings,
    )


def _validate_citation_refs(
    parsed: dict[str, Any],
    section: briefing_config.BriefingSection,
    entry_where: str,
    citations: dict[str, Citation],
    used_items: dict[str, str],
    findings: list[OutputFinding],
) -> None:
    refs = parsed.get("citation_refs")
    if not isinstance(refs, list) or not refs:
        findings.append(OutputFinding(
            "ERROR",
            "structured_citations",
            f"{entry_where}.citation_refs must be a non-empty array",
        ))
        return
    eligible_categories = set(section.corpus_categories)
    seen_refs: set[str] = set()
    entry_keys: set[str] = set()
    for ref in refs:
        if not isinstance(ref, str) or ref not in citations:
            findings.append(OutputFinding(
                "ERROR",
                "unknown_citation_ref",
                f"{entry_where} contains unknown citation ref {ref!r}",
            ))
            continue
        if ref in seen_refs:
            findings.append(OutputFinding(
                "ERROR",
                "duplicate_citation_ref",
                f"{entry_where} repeats citation ref {ref}",
            ))
            continue
        seen_refs.add(ref)
        citation = citations[ref]
        if citation.category not in eligible_categories:
            findings.append(OutputFinding(
                "ERROR",
                "category_ineligible_ref",
                f"{entry_where} uses {ref} from ineligible category {citation.category}",
            ))
        # Reuse is a story-level question. Two handles for one canonical
        # destination inside one entry render as one link, so they are a
        # consolidation, not a repeat; the same destination in another entry
        # is what ``check_no_repeated_topics`` rejects.
        prior = sorted({
            used_items[key] for key in citation.story_keys() if key in used_items
        })
        if prior:
            findings.append(OutputFinding(
                "ERROR",
                "duplicate_item",
                f"{entry_where} repeats {citation.item_ref}, a story already used by "
                f"{', '.join(prior)}",
            ))
        entry_keys |= citation.story_keys()
    for key in entry_keys:
        used_items.setdefault(key, entry_where)


def _limit_collection(
    section: briefing_config.BriefingSection,
    entries: list[Any],
    excluded: bool,
    where: str,
    findings: list[OutputFinding],
) -> None:
    maximum = section.excluded_stories if excluded else section.target_stories
    if len(entries) > maximum:
        findings.append(OutputFinding(
            "ERROR",
            "structured_item_limit",
            f"{where} has {len(entries)} entries; maximum is {maximum}",
        ))


def _check_exclusion_log_selection(
    sections: dict[str, Any],
    excluded_topics: dict[str, Any],
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> list[OutputFinding]:
    """Mirror ``eval_briefing.check_exclusion_log`` before the selection freezes.

    The schema alone cannot forbid an empty exclusion array (a model may
    legally return ``[]`` for every accountable section), and the Markdown
    checker only runs after prose is drafted. Raising the same finding here,
    against the model-visible citation set, spends a selection-stage
    correction instead of a prose-stage one.
    """
    included_keys = {
        key
        for section_value in sections.values()
        if isinstance(section_value, dict)
        for entry in section_value.get("topics", [])
        if isinstance(entry, dict)
        for ref in entry.get("citation_refs", [])
        if isinstance(ref, str) and ref in citations
        for key in citations[ref].story_keys()
    }
    accountable_with_expected: list[str] = []
    empty_sections: list[str] = []
    for section in config.sections:
        if not section.excluded_stories:
            continue
        eligible_keys = {
            citation.story_key
            for citation in citations.values()
            if citation.category in section.corpus_categories
        }
        if not (eligible_keys - included_keys):
            continue
        accountable_with_expected.append(section.name)
        entries = excluded_topics.get(section.name)
        if not isinstance(entries, list) or not entries:
            empty_sections.append(section.name)
    if accountable_with_expected and len(empty_sections) == len(accountable_with_expected):
        return [OutputFinding(
            "ERROR",
            "exclusion_log_empty",
            "every accountable section with eligible unreported items has an "
            f"empty exclusion log: {', '.join(empty_sections)}",
        )]
    return []


def validate_selection(
    selection: Any,
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> list[OutputFinding]:
    """Validate the first pass without accepting any model-authored prose."""
    findings: list[OutputFinding] = []
    used_items: dict[str, str] = {}

    def check_entry(
        section: briefing_config.BriefingSection,
        entry: Any,
        entry_where: str,
        _excluded: bool,
    ) -> None:
        parsed = _object_fields(
            entry,
            required={"citation_refs"},
            where=entry_where,
            findings=findings,
        )
        if parsed is not None:
            _validate_citation_refs(
                parsed, section, entry_where, citations, used_items, findings
            )

    parsed = _validate_structure(
        selection,
        config,
        findings,
        prefix="selection",
        collection_hook=_limit_collection,
        check_entry=check_entry,
    )
    if parsed is not None and not any(finding.level == "ERROR" for finding in findings):
        findings.extend(_check_exclusion_log_selection(*parsed, config, citations))
    return findings


def validate_prose_output(
    prose: Any,
    config: briefing_config.BriefingConfig,
    selection: dict[str, Any],
) -> list[OutputFinding]:
    """Validate prose-only output against frozen entry counts and positions."""
    findings: list[OutputFinding] = []

    def check_frozen_count(
        section: briefing_config.BriefingSection,
        entries: list[Any],
        excluded: bool,
        where: str,
        rows_findings: list[OutputFinding],
    ) -> None:
        expected = len(
            selection["excluded_topics"][section.name]
            if excluded
            else selection["sections"][section.name]["topics"]
        )
        if len(entries) != expected:
            rows_findings.append(OutputFinding(
                "ERROR",
                "frozen_selection_count",
                f"{where} has {len(entries)} entries; frozen selection requires {expected}",
            ))

    def check_entry(
        _section: briefing_config.BriefingSection,
        entry: Any,
        entry_where: str,
        excluded: bool,
    ) -> None:
        parsed = _object_fields(
            entry,
            required=_prose_fields(excluded),
            where=entry_where,
            findings=findings,
        )
        if parsed is not None:
            _check_prose(parsed, entry_where, excluded, findings)

    _validate_structure(
        prose,
        config,
        findings,
        prefix="prose",
        collection_hook=check_frozen_count,
        check_entry=check_entry,
    )
    return findings


def attach_frozen_selection(
    selection: dict[str, Any],
    prose: Any,
    config: briefing_config.BriefingConfig,
) -> dict[str, Any]:
    """Attach code-frozen references by position, ignoring model citation fields."""
    prose_root = prose if isinstance(prose, dict) else {}
    prose_sections = prose_root.get("sections")
    if not isinstance(prose_sections, dict):
        prose_sections = {}
    prose_excluded = prose_root.get("excluded_topics")
    if not isinstance(prose_excluded, dict):
        prose_excluded = {}

    def attach_entries(
        selected_entries: list[dict[str, Any]],
        model_entries: Any,
        *,
        excluded: bool,
    ) -> list[dict[str, Any]]:
        rows = model_entries if isinstance(model_entries, list) else []
        completed: list[dict[str, Any]] = []
        prose_key = "reason" if excluded else "summary"
        for index, selected in enumerate(selected_entries):
            model_entry = rows[index] if index < len(rows) and isinstance(rows[index], dict) else {}
            completed.append({
                "headline": model_entry.get("headline"),
                prose_key: model_entry.get(prose_key),
                "citation_refs": copy.deepcopy(selected["citation_refs"]),
            })
        return completed

    sections: dict[str, Any] = {}
    excluded_topics: dict[str, Any] = {}
    for section in config.sections:
        model_section = prose_sections.get(section.name)
        model_topics = model_section.get("topics") if isinstance(model_section, dict) else None
        sections[section.name] = {
            "topics": attach_entries(
                selection["sections"][section.name]["topics"],
                model_topics,
                excluded=False,
            )
        }
        if section.excluded_stories:
            excluded_topics[section.name] = attach_entries(
                selection["excluded_topics"][section.name],
                prose_excluded.get(section.name),
                excluded=True,
            )
    return {
        "schema_version": prose_root.get("schema_version"),
        "sections": sections,
        "excluded_topics": excluded_topics,
    }


def detach_prose(
    output: dict[str, Any],
    config: briefing_config.BriefingConfig,
) -> dict[str, Any]:
    """Return the prose-only view of an attached candidate for correction."""
    return {
        "schema_version": output.get("schema_version"),
        "sections": {
            section.name: {
                "topics": [
                    {
                        "headline": entry.get("headline"),
                        "summary": entry.get("summary"),
                    }
                    for entry in output.get("sections", {}).get(section.name, {}).get("topics", [])
                    if isinstance(entry, dict)
                ]
            }
            for section in config.sections
        },
        "excluded_topics": {
            section.name: [
                {
                    "headline": entry.get("headline"),
                    "reason": entry.get("reason"),
                }
                for entry in output.get("excluded_topics", {}).get(section.name, [])
                if isinstance(entry, dict)
            ]
            for section in config.sections
            if section.excluded_stories
        },
    }


def validate_output(
    output: Any,
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
) -> list[OutputFinding]:
    """Independently validate the owned structured-output contract."""
    findings: list[OutputFinding] = []
    used_items: dict[str, str] = {}

    def check_entry(
        section: briefing_config.BriefingSection,
        entry: Any,
        entry_where: str,
        excluded: bool,
    ) -> None:
        parsed = _object_fields(
            entry,
            required=_prose_fields(excluded) | {"citation_refs"},
            where=entry_where,
            findings=findings,
        )
        if parsed is None:
            return
        _check_prose(parsed, entry_where, excluded, findings)
        _validate_citation_refs(
            parsed, section, entry_where, citations, used_items, findings
        )

    _validate_structure(
        output,
        config,
        findings,
        prefix="",
        collection_hook=_limit_collection,
        check_entry=check_entry,
    )
    return findings


def _date_label(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    return f"{parsed:%B} {parsed.day}, {parsed:%Y}"


def _corpus_date_label(corpus: dict[str, Any]) -> str:
    return _date_label(corpus.get("report_date", corpus["generated_at"]))


def _complete_item_citations(
    refs: list[str],
    citations: dict[str, Citation],
) -> list[CitationDestination]:
    """Expand selected items to every distinct code-owned destination.

    A model chooses evidence items, not presentation details. In particular, an
    HN article and its discussion page are a deterministic pair that the
    renderer owns. Canonical destination deduplication keeps self-posts from
    rendering the same URL twice.
    """
    completed: list[CitationDestination] = []
    seen_destinations: set[str] = set()
    for ref in dict.fromkeys(refs):
        for destination_record in citations[ref].destinations():
            destination = corpus_schema.canonicalize_url(destination_record.url)
            if destination in seen_destinations:
                continue
            seen_destinations.add(destination)
            completed.append(destination_record)
    return completed


def _topic_lines(
    entry: dict[str, Any],
    citations: dict[str, Citation],
    *,
    excerpt: bool = False,
    promoted: bool = False,
) -> list[str]:
    refs = entry["citation_refs"]
    # Consolidation is a story-level fact, like reuse: two handles for one
    # canonical destination render one link, so they are one story, not two.
    stories = {citations[ref].story_key for ref in refs}
    # The checker's topic grammar tolerates exactly one *(...)* group between
    # the headline and the em dash, so consolidation keeps that marker group.
    # Evidence substitutions and log promotions use separate literal tags.
    labels = []
    if len(stories) > 1:
        labels.append("consolidated")
    marker = f" *({' · '.join(labels)})*" if labels else ""
    tags = "".join(
        f" [{tag}]"
        for tag, present in ((PROMOTION_TAG, promoted), ("verbatim", excerpt))
        if present
    )
    headline = _single_line(entry["headline"])
    summary = _single_line(entry["summary"])
    lines = [f"**{headline}**{marker}{tags} — {summary}"]
    for citation in _complete_item_citations(refs, citations):
        prefix = "HN: " if citation.kind == "discussion" else ""
        lines.append(f"🔗 {prefix}{eval_briefing.link_spelling(citation.url)}")
    return lines + [""]


def render_briefing(
    output: dict[str, Any],
    corpus: dict[str, Any],
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
    repair_actions: Sequence[dict[str, str]] = (),
) -> str:
    """Render validated structured output into the existing Markdown contract.

    ``repair_actions`` labels two kinds of code-owned change on the entry it
    affected. A summary swapped for its cited excerpt
    (``repair_structural_output``) gets a [verbatim] tag, so readers can tell
    producer-substituted prose from model prose. A topic moved up from its
    section's accountability log (``promote_excluded_to_underfilled``) gets a
    [promoted from the accountability log] tag: the story is reported on the
    model's own ranking but did not occupy a slot by the model's own choice,
    and the tag is also what explains a log one entry shorter than its target.
    """
    swapped = {
        action["path"]
        for action in repair_actions
        if action["action"] == "replace_summary_with_excerpt"
    }
    promoted_paths = {
        action["path"]
        for action in repair_actions
        if action["action"] == PROMOTION_ACTION
    }
    lines = [
        f"# Daily Briefing — {_corpus_date_label(corpus)}",
        "",
        f"Corpus window: {corpus['cutoff']} → {corpus['generated_at']}",
        "",
    ]
    sections = output["sections"]
    index = 0
    while index < len(config.sections):
        section = config.sections[index]
        if section.group is None:
            lines.extend([f"## {section.name}", ""])
            for topic_index, entry in enumerate(sections[section.name]["topics"]):
                path = f"topics.{section.name}[{topic_index}]"
                lines.append(f"<!-- story: {path} -->")
                lines.extend(_topic_lines(
                    entry, citations,
                    excerpt=path in swapped,
                    promoted=path in promoted_paths,
                ))
            index += 1
            continue
        group = section.group
        lines.extend([f"## {group}", ""])
        while index < len(config.sections) and config.sections[index].group == group:
            grouped = config.sections[index]
            lines.extend([f"**{grouped.name} ({grouped.target_stories} slots)**", ""])
            for topic_index, entry in enumerate(sections[grouped.name]["topics"]):
                path = f"topics.{grouped.name}[{topic_index}]"
                lines.append(f"<!-- story: {path} -->")
                lines.extend(_topic_lines(
                    entry, citations,
                    excerpt=path in swapped,
                    promoted=path in promoted_paths,
                ))
            index += 1

    if any(section.excluded_stories for section in config.sections):
        lines.extend(["---", "", "### Excluded Topics (accountability log)", ""])
        excluded = output["excluded_topics"]
        for section in config.sections:
            if not section.excluded_stories:
                continue
            lines.append(f"**{section.name}**")
            for exc_index, entry in enumerate(excluded[section.name]):
                rendered_refs = []
                for citation in _complete_item_citations(
                    entry["citation_refs"], citations
                ):
                    prefix = "HN: " if citation.kind == "discussion" else ""
                    rendered_refs.append(f"🔗 {prefix}{eval_briefing.link_spelling(citation.url)}")
                lines.append(
                    f"<!-- story: excluded_topics.{section.name}[{exc_index}] -->"
                )
                lines.append(
                    f"- *{_single_line(entry['headline'])}* — {_single_line(entry['reason'])} "
                    + " ".join(rendered_refs)
                )
            lines.append("")

    undated_sources = corpus_schema.undated_source_records(corpus)
    if corpus.get("errors") or undated_sources:
        failures = [
            {
                "source_type": error["source_type"],
                "source_id": error["source_id"],
                "status": error["status"],
            }
            for error in corpus["errors"]
        ]
        health_manifest: dict[str, Any] = {"failed_sources": failures}
        if undated_sources:
            health_manifest["undated_sources"] = undated_sources
        lines.extend([
            "---",
            "",
            "### Corpus health",
            "Coverage was degraded by the source failures, empty responses, or undated drops listed below.",
            "",
            "```json",
            json.dumps(health_manifest, ensure_ascii=False, separators=(",", ":")),
            "```",
            "",
        ])
    return "\n".join(lines).rstrip() + "\n"


def _preview_text(value: Any, fallback: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return fallback
    return str(redact_destinations(value.strip()))


def _finding_value(finding: Any, key: str) -> Any:
    if isinstance(finding, dict):
        return finding.get(key)
    return getattr(finding, key, None)


def _preview_entries(
    entries: Any,
    *,
    citations: dict[str, Citation],
    excluded: bool,
    path_prefix: str,
) -> list[str]:
    if not isinstance(entries, list):
        return ["_Candidate did not provide an entry list._", ""]
    lines: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            lines.extend(["_Malformed candidate entry omitted._", ""])
            continue
        headline = _preview_text(entry.get("headline"), "[missing headline]")
        prose_key = "reason" if excluded else "summary"
        prose = entry.get(prose_key)
        if excluded and not isinstance(prose, str) and isinstance(entry.get("summary"), str):
            prose = entry["summary"]
            prose_note = " _(candidate supplied this as `summary`, not `reason`)_"
        else:
            prose_note = ""
        rendered_prose = _preview_text(prose, "[missing candidate text]")
        marker = "- " if excluded else ""
        # The anchor must directly precede the headline line: the site renderer
        # binds a finding's structured path to the next headline it sees.
        lines.append(f"<!-- story: {path_prefix}[{index}] -->")
        lines.append(f"{marker}**{headline}** — {rendered_prose}{prose_note}")
        refs = entry.get("citation_refs")
        if isinstance(refs, list):
            known_refs: list[str] = []
            for ref in refs:
                citation = citations.get(ref) if isinstance(ref, str) else None
                if citation is None:
                    lines.append("  - Unknown citation reference omitted.")
                    continue
                known_refs.append(ref)
            for destination in _complete_item_citations(known_refs, citations):
                prefix = "HN: " if destination.kind == "discussion" else ""
                lines.append(f"🔗 {prefix}{eval_briefing.link_spelling(destination.url)}")
        else:
            lines.append("  - No citation references supplied.")
        lines.append("")
    return lines


def render_candidate_preview(
    output: Any,
    corpus: dict[str, Any],
    config: briefing_config.BriefingConfig,
    citations: dict[str, Citation],
    findings: list[Any],
    outcome: Outcome,
) -> str:
    """Render a quarantined best-effort preview without creating a publishable artifact."""
    lines = [
        f"Candidate date: {_corpus_date_label(corpus)}",
        f"Corpus window: {corpus['cutoff']} → {corpus['generated_at']}",
        "",
    ]
    root = output if isinstance(output, dict) else {}
    sections_value = root.get("sections")
    sections: dict[Any, Any] = sections_value if isinstance(sections_value, dict) else {}
    for section in config.sections:
        lines.extend([f"## {section.name}", ""])
        section_value = sections.get(section.name)
        topics = section_value.get("topics") if isinstance(section_value, dict) else None
        lines.extend(_preview_entries(
            topics,
            citations=citations,
            excluded=False,
            path_prefix=f"topics.{section.name}",
        ))

    lines.extend(["---", "", "### Excluded Topics (candidate)", ""])
    excluded_value = root.get("excluded_topics")
    excluded_topics: dict[Any, Any] = (
        excluded_value if isinstance(excluded_value, dict) else {}
    )
    for section in config.sections:
        if not section.excluded_stories:
            continue
        lines.extend([f"**{section.name}**", ""])
        lines.extend(
            _preview_entries(
                excluded_topics.get(section.name),
                citations=citations,
                excluded=True,
                path_prefix=f"excluded_topics.{section.name}",
            )
        )

    return "\n".join(lines).rstrip() + "\n" + render_validation_status(
        findings, corpus, outcome=outcome
    )


def render_validation_status(
    findings: list[Any],
    corpus: dict[str, Any],
    *,
    outcome: Outcome | None = None,
) -> str:
    errors = [
        finding
        for finding in findings
        if _finding_value(finding, "level") == eval_briefing.ERROR
    ]
    warnings = [
        finding
        for finding in findings
        if _finding_value(finding, "level") == eval_briefing.WARN
    ]
    source_issues = corpus.get("errors", [])
    undated_sources = corpus_schema.undated_source_records(corpus)
    resolved = outcome or classify_outcome(
        findings,
        source_issues,
        coverage_degraded=corpus_schema.corpus_health_degraded(corpus),
    )
    disposition_label = resolved.disposition.replace("_", " ").upper()
    lines = [
        "",
        "### Run outcome",
        f"**Disposition: {disposition_label}**",
        "",
        f"- Protocol: `{resolved.protocol}`",
        f"- Contract: `{resolved.contract}`",
        f"- Evidence: `{resolved.evidence}`",
        f"- Coverage: `{resolved.coverage}`",
        "",
    ]
    for group, rows in (("Errors", errors), ("Warnings", warnings)):
        lines.append(f"**{group}**")
        if rows:
            lines.extend(
                f"- {_finding_value(row, 'level')} "
                f"[{finding_domain(str(_finding_value(row, 'check')))}/"
                f"{_finding_value(row, 'check')}] — Cause: "
                f"{_preview_text(_finding_value(row, 'message'), '[missing finding detail]')}"
                for row in rows
            )
        else:
            lines.append("None")
        lines.append("")
    lines.append("**Source issues**")
    if source_issues:
        for issue in source_issues:
            # Every field is redacted via _preview_text and fetched with
            # .get(): each comes from the same untrusted fetch and is
            # re-scanned by the checker when complete_briefing re-evaluates
            # the completed briefing, so a destination in any of them would
            # otherwise self-trip ungrounded_link. Validated corpora constrain
            # status to a code-owned enum and guarantee every key, but this
            # renderer also runs on failure paths, so it must not KeyError on
            # a malformed record.
            lines.append(
                "- "
                f"source_type={_preview_text(issue.get('source_type'), '[missing]')}; "
                f"source_id={_preview_text(issue.get('source_id'), '[missing]')}; "
                f"status={_preview_text(issue.get('status'), '[missing]')}; "
                f"error_type={_preview_text(issue.get('error_type'), '[missing]')}; "
                f"message={_preview_text(issue.get('message'), '[missing source issue detail]')}"
            )
    else:
        lines.append("None")
    lines.append("")
    lines.append("**Undated source drops**")
    if undated_sources:
        for issue in undated_sources:
            lines.append(
                "- "
                f"source_type={_preview_text(issue['source_type'], '[missing]')}; "
                f"source_id={_preview_text(issue['source_id'], '[missing]')}; "
                f"count={issue['count']}"
            )
    else:
        lines.append("None")
    return "\n".join(lines).rstrip() + "\n"


def complete_briefing(
    rendered: str,
    corpus: dict[str, Any],
    config: briefing_config.BriefingConfig,
) -> tuple[str, list[eval_briefing.Finding], Outcome]:
    """Check a rendered briefing and append its code-owned validation footer.

    The footer starts at ``### Run outcome``, a heading the checker's section
    parser ignores, and every untrusted value in it passes through
    ``_preview_text``, so appending it cannot change the findings. The
    completed text is checked once more to prove that; publication then
    compares these exact bytes.
    """
    findings = eval_briefing.evaluate(corpus, rendered, config)
    outcome = classify_outcome(
        findings, corpus.get("errors", []),
        coverage_degraded=corpus_schema.corpus_health_degraded(corpus))
    completed = rendered.rstrip() + "\n" + render_validation_status(
        findings, corpus, outcome=outcome
    )
    if eval_briefing.evaluate(corpus, completed, config) != findings:
        raise ValueError("the validation footer changed the completed briefing's findings")
    return completed, findings, outcome
