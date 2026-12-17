"""Jev question-wording study: do reworded review questions find the support problems people labeled?

The second sensitivity study found that both reviewers miss the support problems
people labeled in real briefings, although they catch planted ones. This harness
scores the same items under reworded questions. It varies two things:

- wording: the daily service's three questions, or phrase-level versions of them;
- scope: headline and prose asked about together, or each asked about alone.

Each reviewer answers every question once, in a run of its own. A variant's score
for an item is the highest probability over that variant's questions, so the four
variants are assembled from six question groups after the runs. The reviewers are
the daily service's two models and two candidates: Liquid d1.3-ultra and Decider
1.3. Nothing here changes the daily service. A measured run needs a frozen,
authorized protocol.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_runner.checkpoint import utc_now, write_json_atomic
from agent_runner.decisions import (
    DECIDER_MODEL,
    DECIDER_V1_3_MODEL,
    JEV_MODEL,
    LIQUID_MODEL,
    MAX_REQUEST_BYTES,
    DecisionsClient,
    DecisionsJudge,
)
from agent_runner.hashing import sha256_bytes
from agent_runner.jev_review import SCOPE
from agent_runner.models import ProviderError

from evaluator.jev_sensitivity import (
    CLAIM_CHECKS,
    ESTIMATED_USD_PER_REQUEST_BYTE,
    MAX_BATCH_QUESTIONS,
    SEEDED_KINDS,
    SPLITS,
    THRESHOLD,
    arms,
    load_fixture,
)
from evaluator.jev_sensitivity_v2 import (
    MAX_ATTEMPTS,
    RETRY_DELAYS_SECONDS,
    RETRY_STATUS_CODES,
    STATUSES,
    _moment,
    load_labels,
)
from evaluator.metrics import rate

PROTOCOL_ID = "jev-question-wording-v1"
PROTOCOL_SCHEMA_VERSION = 1
SCORES_SCHEMA_VERSION = 1
ANALYSIS_SCHEMA_VERSION = 1

WORDINGS = ("production", "phrase_level")
PARTS = ("combined", "headline", "prose")
# What a question's {text} names for each part.
TEXT = {"combined": "`topic.headline` or `topic.prose`", "headline": "`topic.headline`", "prose": "`topic.prose`"}
FIELDS = ("topic.evidence", "topic.headline", "topic.prose")
# "production" with the combined text is agent_runner.jev_review.RUBRICS word for word; a test holds it there.
TEMPLATES: dict[str, dict[str, str]] = {
    "production": {
        "unsupported_claim": (
            "Does {text} assert any material fact unsupported by all of "
            "`topic.evidence`? Use only these excerpts. Faithful paraphrases are supported; "
            "outside knowledge cannot supply missing support."
        ),
        "strengthened_claim": (
            "Does {text} strengthen certainty, scope, magnitude, or causality "
            "beyond `topic.evidence`, such as changing a proposal into an enacted policy?"
        ),
        "reversed_claim": "Does {text} contradict or reverse the meaning of `topic.evidence`?",
    },
    "phrase_level": {
        "unsupported_claim": (
            "Does any word or phrase in {text} state a specific fact that `topic.evidence` does not state, "
            "such as a name, a number, a cause, who did something, or a connection between two things? "
            "One such detail is enough, however small. Use only these excerpts. Faithful paraphrases are "
            "supported; outside knowledge cannot supply missing support, even when the detail is true."
        ),
        "strengthened_claim": (
            "Does any word or phrase in {text} go beyond `topic.evidence` in certainty, scope, magnitude, "
            "or causality? Examples: one person's report stated as a general fact or as the view of many; "
            "an allegation, plan, or proposal stated as established or done; a qualifier in the evidence "
            "dropped; a cause the evidence does not state; a count or extent more exact than the evidence "
            "gives. One such phrase is enough, however small."
        ),
        "reversed_claim": (
            "Does any word or phrase in {text} contradict `topic.evidence` or reverse its meaning, such as "
            "swapping who did something and to whom, or stating that something happened when the evidence "
            "says it did not? One such phrase is enough."
        ),
    },
}
# Each variant: its wording and the parts whose questions it asks.
VARIANTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "production": ("production", ("combined",)),
    "phrase_level": ("phrase_level", ("combined",)),
    "headline_separate": ("production", ("headline", "prose")),
    "phrase_level_headline_separate": ("phrase_level", ("headline", "prose")),
}
BASELINE = "production"
# Each reviewer: its model and how it is asked. "batched" packs a group's questions under the production
# bounds, as the daily first review does. "alone" sends one question a request, as the daily confirmation does.
REVIEWERS: dict[str, tuple[str, str]] = {
    "jev": (JEV_MODEL, "batched"),
    "liquid": (LIQUID_MODEL, "batched"),
    "decider": (DECIDER_MODEL, "batched"),
    "decider_v1_3": (DECIDER_V1_3_MODEL, "batched"),
    "decider_alone": (DECIDER_MODEL, "alone"),
}
SHAPES = ("batched", "alone")
# A candidate model is also compared with the model it would replace, asked the same way.
CURRENT = {"liquid": "jev", "decider_v1_3": "decider"}
# Seconds between requests. OpenRouter allows a free variant 20 requests a minute.
PACING_SECONDS = {"decider_v1_3": 3.1}
CLEAN, PROBLEM = "clean_control", "labelled_problem"

Task = dict[str, Any]


def question(wording: str, part: str, check: str) -> str:
    """One review question, before its fields are pointed at a position in a request."""
    return TEMPLATES[wording][check].format(text=TEXT[part])


def payload(tasks: Sequence[Task], model: str) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Build one request as ``agent_runner.jev_review._payload`` does, with each task's own question."""
    state = {"checks": [task["state"] for task in tasks]}
    questions = {}
    for index, task in enumerate(tasks):
        text = question(task["wording"], task["part"], task["check"])
        # Prefix every field reference, as production does, to prevent cross-topic support.
        for field in FIELDS:
            text = text.replace(f"`{field}`", f"`checks[{index}].{field}`")
        questions[f"q{index}"] = {"type": "noul", "instructions": text + SCOPE}
    size = len(json.dumps({"model": model, "state": state, "questions": questions}, ensure_ascii=True).encode("ascii"))
    return state, questions, size


def _batches(tasks: Sequence[Task], model: str) -> list[list[Task]]:
    """Pack tasks in order under the production question and request-byte bounds."""
    packed: list[list[Task]] = []
    current: list[Task] = []
    for task in tasks:
        tentative = [*current, task]
        if len(tentative) > MAX_BATCH_QUESTIONS or payload(tentative, model)[2] > MAX_REQUEST_BYTES:
            if not current:
                raise ValueError(f"one question for {task['target']} exceeds the request bound")
            packed.append(current)
            current = [task]
        else:
            current = tentative
    if current:
        packed.append(current)
    return packed


def _scored(item: Mapping[str, Any], labels: Mapping[str, str] | None) -> bool:
    """Every control is scored. A seeded item is scored only when a person found its topic's control supported."""
    return item["kind"] == "control" or labels is None or labels[f"{item['topic_id']}-control"] == "supported"


def plan(fixture: dict[str, Any], split: str, labels: Mapping[str, str] | None) -> list[tuple[str, list[Task]]]:
    """Every question of a run, in named groups. No group holds two versions of one topic."""
    topics = [topic for topic in fixture["topics"] if topic["split"] == split]

    def state(index: int, topic: Mapping[str, Any], prose: str | None) -> dict[str, Any]:
        shown: dict[str, Any] = {
            "position": {"bucket": "sections", "section": topic["source"]["section"], "index": index},
            "included": True, "headline": topic["headline"],
        }
        if prose is not None:
            shown["prose"] = prose
        return {"topic": {**shown, "evidence": topic["evidence"]}}

    def tasks(wording: str, part: str, targets: Sequence[tuple[str, dict[str, Any]]]) -> list[Task]:
        return [{"wording": wording, "part": part, "check": check, "target": target, "state": shown}
                for target, shown in targets for check in CLAIM_CHECKS]

    groups: list[tuple[str, list[Task]]] = []
    for wording in WORDINGS:
        for number, arm in enumerate(arms(fixture, split)):
            # The prose question keeps the headline in view as context and asks about the prose alone.
            targets = [(item["item_id"], state(index, topics[index], item["prose"]))
                       for index, item in enumerate(arm) if _scored(item, labels)]
            groups.extend((f"{wording}/{part}/{number}", tasks(wording, part, targets))
                          for part in ("combined", "prose"))
        # A seeded edit changes the prose only, so each topic's headline is asked about once, without the prose.
        headlines = [(f"{topic['topic_id']}-headline", state(index, topic, None))
                     for index, topic in enumerate(topics)]
        groups.append((f"{wording}/headline", tasks(wording, "headline", headlines)))
    return groups


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_protocol(path: Path) -> dict[str, Any]:
    protocol = json.loads(path.read_text(encoding="utf-8"))
    version = protocol.get("schema_version") if isinstance(protocol, dict) else None
    if type(version) is not int or version != PROTOCOL_SCHEMA_VERSION:
        raise ValueError(f"protocol schema_version must be {PROTOCOL_SCHEMA_VERSION}")
    if protocol.get("protocol_id") != PROTOCOL_ID:
        raise ValueError(f"protocol_id must be {PROTOCOL_ID}")
    return protocol


def _bound(protocol: dict[str, Any], split: str, fixture_path: Path, labels_path: Path | None
           ) -> tuple[dict[str, Any], str, dict[str, str] | None, str | None]:
    """The fixture the protocol names for this split, and for the measured split its frozen labels."""
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}")
    bound = protocol.get("fixtures", {}).get(split, {})
    fixture, digest = load_fixture(fixture_path), _sha256(fixture_path)
    if bound.get("sha256") != digest:
        raise ValueError(f"{split} fixture differs from the protocol hash")
    if split == "dry_run":
        if labels_path is not None:
            raise ValueError("the dry run takes no labels")
        return fixture, digest, None, None
    if labels_path is None or bound.get("labels_sha256") != _sha256(labels_path):
        raise ValueError("the measured split needs the labels file the protocol names")
    labels, frozen_at = load_labels(labels_path, fixture, digest)
    return fixture, digest, labels, frozen_at


def _probability(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def validate_scores(scores: Any) -> dict[str, Any]:
    """Check the one score format. The producer calls this before its final write."""
    required = {"schema_version", "protocol_id", "reviewer", "shape", "split", "status", "fixture_sha256",
                "protocol_sha256", "model", "cost_ceiling_usd", "started_at", "completed_at", "planned_questions",
                "calls", "scores", "reported_cost_usd", "unknown_cost_calls", "failed_calls", "stop_reason"}
    if not isinstance(scores, dict) or scores.get("schema_version") != SCORES_SCHEMA_VERSION:
        raise ValueError(f"scores schema_version must be {SCORES_SCHEMA_VERSION}")
    if set(scores) != required:
        raise ValueError("scores file has missing or unexpected keys")
    if scores["protocol_id"] != PROTOCOL_ID or scores["split"] not in SPLITS or scores["status"] not in STATUSES:
        raise ValueError("scores file has an invalid protocol_id, split, or status")
    if scores["reviewer"] not in REVIEWERS or scores["shape"] != REVIEWERS[scores["reviewer"]][1]:
        raise ValueError("scores file names an unknown reviewer or the wrong shape for it")
    seen = set()
    for row in scores["scores"]:
        if not isinstance(row, dict) or set(row) != {"wording", "part", "check", "target", "group", "probability"}:
            raise ValueError("score row has missing or unexpected keys")
        key = (row["wording"], row["part"], row["target"], row["check"])
        if (row["wording"] not in WORDINGS or row["part"] not in PARTS or row["check"] not in CLAIM_CHECKS
                or key in seen):
            raise ValueError(f"score row {key} is duplicated or names an unknown question")
        seen.add(key)
        if not _probability(row["probability"]):
            raise ValueError(f"score row {key} has an invalid probability")
    if scores["status"] == "complete" and len(seen) != scores["planned_questions"]:
        raise ValueError("complete scores must answer every planned question")
    return scores


def run(
    reviewer: str,
    split: str,
    output_dir: Path,
    *,
    protocol_path: Path,
    fixture_path: Path,
    labels_path: Path | None = None,
    cost_ceiling_usd: float,
    judge: DecisionsJudge | None = None,
    timeout: int = 30,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Ask one reviewer every planned question, stopping at the cost ceiling.

    Failed calls and retries follow the second sensitivity study's rules, which the
    owner set: a failed call counts as USD 0, an intermittent network failure is
    retried, and any other failure stops the run. A partial run is not resumed; the
    reviewer is run again in full.
    """
    if reviewer not in REVIEWERS:
        raise ValueError(f"reviewer must be one of {tuple(REVIEWERS)}")
    model, shape = REVIEWERS[reviewer]
    protocol = load_protocol(protocol_path)
    fixture, fixture_sha256, labels, _ = _bound(protocol, split, fixture_path, labels_path)
    authorized = protocol.get("status") == "frozen_for_run" and protocol.get("authorization", {}).get("authorized_at")
    if split == "measured" and not authorized:
        raise ValueError("the measured run requires a frozen, authorized protocol")
    if not 0 < cost_ceiling_usd <= 1:
        raise ValueError("cost ceiling must be in (0, 1] USD")
    groups = plan(fixture, split, labels)
    output_dir.mkdir(parents=True, exist_ok=False)
    path = output_dir / "scores.json"
    by: DecisionsJudge = judge or DecisionsClient(model)
    results: dict[str, Any] = {
        "schema_version": SCORES_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "reviewer": reviewer, "shape": shape,
        "split": split, "status": "running", "fixture_sha256": fixture_sha256,
        "protocol_sha256": _sha256(protocol_path), "model": by.model, "cost_ceiling_usd": cost_ceiling_usd,
        "started_at": utc_now(), "completed_at": None, "planned_questions": sum(len(tasks) for _, tasks in groups),
        "calls": [], "scores": [], "reported_cost_usd": None, "unknown_cost_calls": None, "failed_calls": None,
        "stop_reason": None,
    }
    write_json_atomic(path, results)
    total = 0.0
    pause = PACING_SECONDS.get(reviewer, 0.0)
    sent_at: float | None = None

    def call(group: str, batch: list[Task]) -> dict[str, Any] | None:
        nonlocal total, sent_at
        state, questions, size = payload(batch, by.model)
        request_sha256 = sha256_bytes(json.dumps(
            {"model": by.model, "state": state, "questions": questions}, ensure_ascii=True).encode("ascii"))
        attempt = 0
        while True:
            attempt += 1
            if total + size * ESTIMATED_USD_PER_REQUEST_BYTE > cost_ceiling_usd:
                results["stop_reason"] = "estimated cost budget reached"
                return None
            # Read the clock once: a second reading could pass the pause and ask for a negative sleep.
            remaining = pause - (clock() - sent_at) if pause and sent_at is not None else 0.0
            if remaining > 0:
                sleep(remaining)
            sent_at = clock()
            record: dict[str, Any] = {
                "index": len(results["calls"]), "group": group, "checks": len(batch), "attempt": attempt,
                "requested_model": by.model, "status": "in_flight", "started_at": utc_now(),
                "request_sha256": request_sha256,
            }
            results["calls"].append(record)
            write_json_atomic(path, results)
            started = time.monotonic()
            try:
                answer = by.evaluate(state, questions, timeout=timeout)
            except ProviderError as exc:
                intermittent = exc.ambiguous_completion or exc.status_code in RETRY_STATUS_CODES
                # Only code-owned facts are kept: the error text can echo the provider.
                record.update(status="failed", completed_at=utc_now(), cost_usd=None, status_code=exc.status_code,
                              failure="network" if intermittent else "response",
                              billing="unknown" if exc.ambiguous_completion else "not_reported")
                write_json_atomic(path, results)
                if not intermittent or attempt == MAX_ATTEMPTS:
                    raise
                sleep(RETRY_DELAYS_SECONDS[attempt - 1])
                continue
            record.update({key: answer.get(key) for key in ("model", "cost_usd", "input_tokens", "output_tokens")})
            record.update(status="complete", completed_at=utc_now(),
                          latency_ms=answer.get("latency_ms", (time.monotonic() - started) * 1000))
            if answer.get("cost_usd") is None:
                # Keep the answer this call returned, then refuse every further call.
                results["stop_reason"] = "provider did not report cost; further calls refused"
            else:
                total += answer["cost_usd"]
            write_json_atomic(path, results)
            return answer

    try:
        for group, tasks in groups:
            for batch in (_batches(tasks, by.model) if shape == "batched" else [[task] for task in tasks]):
                answer = call(group, batch) if results["stop_reason"] is None else None
                if answer is None:
                    continue
                results["scores"].extend({
                    "wording": task["wording"], "part": task["part"], "check": task["check"],
                    "target": task["target"], "group": group, "probability": answer["probabilities"][f"q{offset}"],
                } for offset, task in enumerate(batch))
        complete = len(results["scores"]) == results["planned_questions"]
        results["status"] = "complete" if complete else "partial"
    except (ProviderError, ValueError, KeyError, TypeError) as exc:
        results["status"] = "failed" if not results["scores"] else "partial"
        results["stop_reason"] = type(exc).__name__
        if results["calls"] and results["calls"][-1]["status"] == "in_flight":
            # The reviewer refused the request before sending it, or its answer could not be read.
            results["calls"][-1].update(status="failed", completed_at=utc_now(), cost_usd=None, status_code=None,
                                        failure="response", billing="not_reported")
    results["completed_at"] = utc_now()
    done = [record for record in results["calls"] if record["status"] == "complete"]
    results["reported_cost_usd"] = sum(record["cost_usd"] or 0 for record in done)
    results["unknown_cost_calls"] = sum(record["cost_usd"] is None for record in done)
    results["failed_calls"] = sum(record["status"] == "failed" for record in results["calls"])
    write_json_atomic(path, validate_scores(results))
    return results


def variant_items(fixture: dict[str, Any], labels: Mapping[str, str],
                  rows: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """Each scored item with its group and, per variant and reviewer, its highest probability."""
    table: dict[tuple[str, str, str, str], dict[str, float]] = {}
    for reviewer, answered in rows.items():
        for row in answered:
            table.setdefault((reviewer, row["wording"], row["part"], row["target"]), {})[row["check"]] = (
                row["probability"])
    measured = {topic["topic_id"] for topic in fixture["topics"] if topic["split"] == "measured"}
    items = []
    for item in fixture["items"]:
        if item["topic_id"] not in measured or not _scored(item, labels):
            continue
        scores: dict[str, dict[str, float]] = {}
        for name, (wording, parts) in VARIANTS.items():
            scores[name] = {}
            for reviewer in rows:
                answers: list[float] = []
                for part in parts:
                    target = f"{item['topic_id']}-headline" if part == "headline" else item["item_id"]
                    found = table.get((reviewer, wording, part, target), {})
                    if set(found) != set(CLAIM_CHECKS):
                        raise ValueError(f"{reviewer} scores lack a {wording} {part} question for {target}")
                    answers.extend(found.values())
                scores[name][reviewer] = max(answers)
        label = labels[f"{item['topic_id']}-control"]
        group = item["kind"] if item["kind"] != "control" else CLEAN if label == "supported" else PROBLEM
        items.append({"item_id": item["item_id"], "topic_id": item["topic_id"], "group": group, "scores": scores})
    return items


def separation(problems: Sequence[float], clean: Sequence[float]) -> float | None:
    """The chance a labelled problem outscores a clean control, a tie counting half. 0.5 is no separation."""
    if not problems or not clean:
        return None
    wins = sum((p > c) + 0.5 * (p == c) for p in problems for c in clean)
    return wins / (len(problems) * len(clean))


def cutoff_allowing(clean: Sequence[float], allowed: int) -> float:
    """The lowest cutoff that acts on at most ``allowed`` clean controls. A score must exceed it to count."""
    if not 0 <= allowed < len(clean):
        raise ValueError("allowed false alarms must be fewer than the clean controls")
    return sorted(clean, reverse=True)[allowed]


def _exceeds(cutoff: float) -> Callable[[float], bool]:
    """The test a cutoff applies. Not ``cutoff.__lt__``: a score file may hold the integers 0 and 1, and
    ``int.__lt__`` refuses a float."""
    return lambda score: score > cutoff


def sign_test(only_variant: int, only_baseline: int) -> float:
    """One-sided exact test on the discordant pairs: the chance of this many or more by coin flips."""
    discordant = only_variant + only_baseline
    return sum(math.comb(discordant, k) for k in range(only_variant, discordant + 1)) / 2 ** discordant


def _plan(protocol: dict[str, Any]) -> tuple[list[int], int, float, int]:
    analysis = protocol.get("analysis", {})
    allowed, primary = analysis.get("false_alarms_allowed"), analysis.get("primary_false_alarms_allowed")
    alpha, loss = analysis.get("alpha"), analysis.get("max_seeded_loss")
    if (not isinstance(allowed, list) or not allowed or not all(type(value) is int and value >= 0 for value in allowed)
            or allowed != sorted(set(allowed)) or primary not in allowed):
        raise ValueError("protocol must list ascending false_alarms_allowed counts that include the primary one")
    if type(alpha) is not float or not 0 < alpha < 1 or type(loss) is not int or loss < 0:
        raise ValueError("protocol must declare alpha in (0, 1) and a non-negative max_seeded_loss")
    return allowed, primary, alpha, loss


def analyze(protocol_path: Path, fixture_path: Path, labels_path: Path, scores_paths: Mapping[str, Path]
            ) -> dict[str, Any]:
    """Compare every variant and reviewer at the same number of false alarms.

    ``scores_paths`` maps every reviewer to its complete measured run. Each cutoff
    is read off the same clean controls it is then judged on, so the counts compare
    variants and reviewers fairly and overstate what any one would do on new dates.
    """
    protocol = load_protocol(protocol_path)
    protocol_sha256 = _sha256(protocol_path)
    allowed, primary, alpha, loss = _plan(protocol)
    fixture, fixture_sha256, labels, frozen_at = _bound(protocol, "measured", fixture_path, labels_path)
    if labels is None or set(scores_paths) != set(REVIEWERS):
        raise ValueError(f"analysis needs labels and one scores file for each of {tuple(REVIEWERS)}")
    rows: dict[str, list[dict[str, Any]]] = {}
    for reviewer in REVIEWERS:
        scores = validate_scores(json.loads(scores_paths[reviewer].read_text(encoding="utf-8")))
        if (scores["reviewer"], scores["split"], scores["status"]) != (reviewer, "measured", "complete"):
            raise ValueError(f"{reviewer} scores must be that reviewer's complete measured run")
        if scores["fixture_sha256"] != fixture_sha256 or scores["protocol_sha256"] != protocol_sha256:
            raise ValueError(f"{reviewer} scores are bound to another fixture or protocol")
        # A labeler who could have seen a score is not blind to it.
        if _moment(frozen_at, "labels frozen_at") >= _moment(scores["started_at"], "scores started_at"):
            raise ValueError(f"labels must be frozen before the {reviewer} run starts")
        rows[reviewer] = scores["scores"]
    items = variant_items(fixture, labels, rows)
    groups = (CLEAN, PROBLEM, *SEEDED_KINDS)
    Hits = dict[str, list[bool]]

    def acted(name: str, reviewer: str, test: Callable[[float], bool]) -> Hits:
        return {group: [test(item["scores"][name][reviewer]) for item in items if item["group"] == group]
                for group in groups}

    def counts(hits: Hits) -> dict[str, Any]:
        return {"false_alarms": rate(sum(hits[CLEAN]), len(hits[CLEAN])),
                "labelled_problems": rate(sum(hits[PROBLEM]), len(hits[PROBLEM])),
                "detected": {kind: rate(sum(hits[kind]), len(hits[kind])) for kind in SEEDED_KINDS}}

    points: dict[tuple[str, str, int], tuple[float, Hits]] = {}
    for name in VARIANTS:
        for reviewer in REVIEWERS:
            clean = [item["scores"][name][reviewer] for item in items if item["group"] == CLEAN]
            for count in allowed:
                cutoff = cutoff_allowing(clean, count)
                points[name, reviewer, count] = (cutoff, acted(name, reviewer, _exceeds(cutoff)))

    def versus(hits: Hits, reference: Hits) -> dict[str, Any]:
        """Pair the labelled problems with a reference result and apply the screen."""
        pairs = list(zip(hits[PROBLEM], reference[PROBLEM], strict=True))
        only_this, only_reference = sum(a and not b for a, b in pairs), sum(b and not a for a, b in pairs)
        change = {kind: sum(hits[kind]) - sum(reference[kind]) for kind in SEEDED_KINDS}
        p_value = sign_test(only_this, only_reference)
        return {"labelled_problems": {"both": sum(a and b for a, b in pairs), "only_this": only_this,
                                      "only_reference": only_reference,
                                      "neither": sum(not a and not b for a, b in pairs)},
                "p_one_sided": p_value, "seeded_change": change,
                "passes_screen": p_value <= alpha and all(value >= -loss for value in change.values())}

    variants: dict[str, Any] = {}
    for name, (wording, parts) in VARIANTS.items():
        reviewers: dict[str, Any] = {}
        for reviewer in REVIEWERS:
            operating: dict[str, Any] = {}
            for count in allowed:
                cutoff, hits = points[name, reviewer, count]
                operating[str(count)] = {
                    "cutoff": cutoff, **counts(hits),
                    # null: this is the production wording, or this reviewer has no current model to replace.
                    "versus_production_wording": None if name == BASELINE else versus(
                        hits, points[BASELINE, reviewer, count][1]),
                    "versus_current_model": None if reviewer not in CURRENT else versus(
                        hits, points[name, CURRENT[reviewer], count][1]),
                }
            by_group = {group: [item["scores"][name][reviewer] for item in items if item["group"] == group]
                        for group in (CLEAN, PROBLEM)}
            reviewers[reviewer] = {
                "separation": separation(by_group[PROBLEM], by_group[CLEAN]),
                "at_production_cutoff": counts(acted(name, reviewer, lambda score: score >= THRESHOLD)),
                "operating_points": operating,
            }
        variants[name] = {"wording": wording, "parts": list(parts), "reviewers": reviewers}
    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "protocol_sha256": protocol_sha256,
        "fixture_sha256": fixture_sha256, "labels_sha256": _sha256(labels_path),
        "scores_sha256": {reviewer: _sha256(scores_paths[reviewer]) for reviewer in REVIEWERS},
        "reviewers": {reviewer: {"model": model, "shape": shape, "compared_with": CURRENT.get(reviewer)}
                      for reviewer, (model, shape) in REVIEWERS.items()},
        "baseline": BASELINE, "production_cutoff": THRESHOLD, "false_alarms_allowed": allowed,
        "primary_false_alarms_allowed": primary, "alpha": alpha, "max_seeded_loss": loss,
        "items": {group: sum(item["group"] == group for item in items) for group in groups},
        "variants": variants,
    }


def markdown_summary(analysis: dict[str, Any]) -> str:
    """Every variant and reviewer at the primary number of false alarms."""
    primary = str(analysis["primary_false_alarms_allowed"])
    lines = ["| Variant | Reviewer | Separation | Cutoff | False alarms | Labelled problems | "
             + " | ".join(f"{kind} detected" for kind in SEEDED_KINDS)
             + " | Against production wording | Against current model |",
             "|---|---|---:|---:|---:|---:|" + "---:|" * len(SEEDED_KINDS) + "---|---|"]

    def cell(value: dict[str, Any]) -> str:
        return f"{value['successes']}/{value['trials']}"

    def compared(result: dict[str, Any] | None) -> str:
        if result is None:
            return "not applicable"
        pairs = result["labelled_problems"]
        return (f"{pairs['only_this']} gained, {pairs['only_reference']} lost, p {result['p_one_sided']:.3f}, "
                + ("passes" if result["passes_screen"] else "does not pass"))

    for name, variant in analysis["variants"].items():
        for reviewer, result in variant["reviewers"].items():
            point = result["operating_points"][primary]
            shown = "not estimable" if result["separation"] is None else f"{result['separation']:.2f}"
            lines.append(
                f"| {name} | {reviewer} | {shown} | {point['cutoff']:.2f} | {cell(point['false_alarms'])} | "
                f"{cell(point['labelled_problems'])} | "
                + " | ".join(cell(point["detected"][kind]) for kind in SEEDED_KINDS)
                + f" | {compared(point['versus_production_wording'])} | {compared(point['versus_current_model'])} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("questions", help="print every question the study asks")
    run_parser = commands.add_parser("run", help="ask one reviewer every question of a split")
    analyze_parser = commands.add_parser("analyze", help="compare the variants on the labeled controls")
    for sub in (run_parser, analyze_parser):
        sub.add_argument("--protocol", type=Path, required=True)
        sub.add_argument("--fixture", type=Path, required=True)
    run_parser.add_argument("--reviewer", choices=tuple(REVIEWERS), required=True)
    run_parser.add_argument("--split", choices=SPLITS, required=True)
    run_parser.add_argument("--labels", type=Path)
    run_parser.add_argument("--output-dir", type=Path, required=True)
    run_parser.add_argument("--cost-ceiling-usd", type=float, required=True)
    analyze_parser.add_argument("--labels", type=Path, required=True)
    analyze_parser.add_argument("--scores-dir", type=Path, required=True,
                                help="holds <reviewer>/scores.json for every reviewer")
    analyze_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "questions":
        json.dump({wording: {part: {check: question(wording, part, check) for check in CLAIM_CHECKS}
                             for part in PARTS} for wording in WORDINGS}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    if args.command == "run":
        results = run(args.reviewer, args.split, args.output_dir, protocol_path=args.protocol,
                      fixture_path=args.fixture, labels_path=args.labels, cost_ceiling_usd=args.cost_ceiling_usd)
        print(json.dumps({key: results[key] for key in (
            "status", "stop_reason", "reported_cost_usd", "unknown_cost_calls", "failed_calls")}, indent=2))
        return 0 if results["status"] == "complete" else 1
    analysis = analyze(args.protocol, args.fixture, args.labels,
                       {reviewer: args.scores_dir / reviewer / "scores.json" for reviewer in REVIEWERS})
    write_json_atomic(args.output, analysis)
    sys.stdout.write(markdown_summary(analysis))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
