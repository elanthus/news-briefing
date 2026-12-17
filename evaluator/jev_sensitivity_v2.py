"""Score seeded prose with both reviewers, then compare decision rules at a fixed false-alarm rate.

The first sensitivity study asked Decider only about the checks Jev flagged, so it could
not say how either reviewer behaves at another cutoff, and its controls were untouched,
not verified. This harness changes three things:

* ``run`` asks Jev every prose-support question in production-shaped batches and asks
  Decider every one of them alone, flagged or not. The result is a score matrix.
* ``packet`` writes control topics for human labeling, without scores. On the evaluation
  dates only a control a person labeled ``supported`` counts as clean.
* ``analyze`` picks each rule's cutoffs on the development dates, under a false-alarm
  budget, and reports what those cutoffs do on later dates. Development controls are
  untouched, not verified: a real problem among them counts against the budget, which
  can only make the chosen cutoffs stricter.

A fixture is the first study's format, read by ``evaluator.jev_sensitivity.load_fixture``.

Run with ``python3 -S -m evaluator.jev_sensitivity_v2 run|packet|analyze ...``.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from agent_runner.audit_packets import RUBRIC
from agent_runner.checkpoint import utc_now, write_json_atomic
from agent_runner.decisions import DECIDER_MODEL, JEV_MODEL, DecisionsClient, DecisionsJudge
from agent_runner.hashing import sha256_bytes
from agent_runner.jev_review import _payload
from agent_runner.models import ProviderError

from evaluator.jev_sensitivity import (
    CLAIM_CHECKS,
    ESTIMATED_USD_PER_REQUEST_BYTE,
    SEEDED_KINDS,
    SPLITS,
    arm_tasks,
    arms,
    batches,
    load_fixture,
)
from evaluator.metrics import rate

PROTOCOL_ID = "jev-sensitivity-v2"
PROTOCOL_SCHEMA_VERSION = 2
SCORES_SCHEMA_VERSION = 1
LABELS_SCHEMA_VERSION = 1
PACKET_SCHEMA_VERSION = 1
ANALYSIS_SCHEMA_VERSION = 1
ROLES = ("development", "evaluation")
STATUSES = ("running", "complete", "partial", "failed")
# The October reviewers' vocabulary in agent_runner.audit_packets.RUBRIC, so a control label means what it meant there.
SUPPORT_LABELS = ("supported", "unsupported", "strengthened", "reversed")
CLEAN = "clean_control"
# A development control: nobody checked it, and tuning treats a flag on it as a false alarm.
UNVERIFIED = "unverified_control"
PROBLEM = "labelled_problem"
# A seeded item whose own control a person labeled as a problem: a flag on it cannot be
# attributed to the planted edit, so it is counted and left out of every rate.
CONFOUNDED = "seeded_on_labelled_problem"
# What analyze reads for each role. Only the evaluation controls carry human labels.
INPUTS = (("development", "fixture"), ("development", "scores"),
          ("evaluation", "fixture"), ("evaluation", "scores"), ("evaluation", "labels"))
BUDGETS = ("repair", "person")
ROUTES = ("repair", "person", "pass")
REFERENCE = "jev_alone"
# What the daily service runs: Decider re-asks the flagged question, both cutoffs 0.8.
PRODUCTION_RULE = "confirm_same_check"
PRODUCTION_CUTOFF = 0.8
# How a measured run treats a call that fails. This is the study's rule, set by the owner,
# and it differs from the daily service, where agent_runner.decisions never repeats a
# request and a failed call keeps unknown billing.
# An intermittent network failure is repeated: the same request is sent again, up to
# MAX_ATTEMPTS times in all, after the delays below. Intermittent means the transport
# failed or the provider answered with one of these HTTP statuses.
MAX_ATTEMPTS = 3
RETRY_DELAYS_SECONDS = (2.0, 8.0)
RETRY_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

# check -> (Jev probability, Decider probability)
Scores = Mapping[str, tuple[float, float]]
# reviewer -> check -> cutoff; None for a reviewer the rule does not consult
Cutoffs = dict[str, dict[str, float] | None]
Objective = Callable[[Mapping[str, int], Mapping[str, int]], float]


def _hits(scores: Scores, cutoffs: Cutoffs, reviewer: str) -> list[bool]:
    side = cutoffs[reviewer]
    if side is None:
        raise ValueError(f"rule needs {reviewer} cutoffs")
    column = 0 if reviewer == "jev" else 1
    return [scores[check][column] >= side[check] for check in CLAIM_CHECKS]


def _confirm_same_check(scores: Scores, cutoffs: Cutoffs) -> bool:
    return any(a and b for a, b in zip(_hits(scores, cutoffs, "jev"), _hits(scores, cutoffs, "decider"), strict=True))


# Each rule answers one question: would the daily service act on this item?
RULES: dict[str, Callable[[Scores, Cutoffs], bool]] = {
    "jev_alone": lambda scores, cutoffs: any(_hits(scores, cutoffs, "jev")),
    "decider_alone": lambda scores, cutoffs: any(_hits(scores, cutoffs, "decider")),
    # Decider must agree on the question Jev flagged.
    "confirm_same_check": _confirm_same_check,
    # Decider is asked all three questions about a slot Jev flagged; any one confirms.
    "confirm_any_check": lambda scores, cutoffs: (
        any(_hits(scores, cutoffs, "jev")) and any(_hits(scores, cutoffs, "decider"))
    ),
}
# name -> (rule, cutoff shape). "scalar" shares one cutoff across a reviewer's checks.
# Per-check cutoffs are searched for one reviewer at a time; a per-check search over
# both reviewers at once has more free cutoffs than the development controls can fix.
CONFIGURATIONS: dict[str, tuple[str, str]] = {
    "jev_alone": ("jev_alone", "scalar"),
    "decider_alone": ("decider_alone", "scalar"),
    "confirm_same_check": ("confirm_same_check", "scalar"),
    "confirm_any_check": ("confirm_any_check", "scalar"),
    "jev_alone_per_check": ("jev_alone", "per_check"),
    "decider_alone_per_check": ("decider_alone", "per_check"),
}


# The weight of each seeded kind's detection rate when cutoffs are tuned. The protocol's
# analysis.tuning_objective records the same weights and the reasons for them.
# Strengthened claims count double: they were most of the real problems people found in
# October, and they are the kind the second reviewer lost in the first study. Reversed
# claims are rare in production but the worst to publish, so they are not weighted by
# how often they occur. With equal numbers of each kind, a change of cutoffs is worth
# making only if it gives up fewer than two other catches for each strengthened catch.
OBJECTIVE_WEIGHTS = {"unsupported": 1, "strengthened": 2, "reversed": 1}


def tuning_objective(detected: Mapping[str, int], totals: Mapping[str, int]) -> float:
    """Score one candidate's development detections; ``tune`` keeps the highest score.

    ``detected`` and ``totals`` map each seeded kind (``unsupported``, ``strengthened``,
    ``reversed``) to the development items the candidate catches and to how many there
    are. Every candidate scored here already fits the false-alarm budget.

    The score is the weighted mean of the three detection rates, in [0, 1]. A kind with
    no development items adds nothing. The sum is exact, so two candidates with equal
    weighted detections tie and ``tune`` breaks the tie toward the stricter cutoffs.
    """
    weighted = sum((Fraction(OBJECTIVE_WEIGHTS[kind] * detected[kind], totals[kind])
                    for kind in SEEDED_KINDS if totals[kind]), Fraction(0))
    return float(weighted / sum(OBJECTIVE_WEIGHTS.values()))


def candidates(rule: str, shape: str, grid: Sequence[float]) -> Iterator[Cutoffs]:
    """Every cutoff assignment the protocol's grid allows for one rule."""
    values = itertools.product(grid, repeat=len(CLAIM_CHECKS)) if shape == "per_check" else (
        (cutoff,) * len(CLAIM_CHECKS) for cutoff in grid)
    sides = [dict(zip(CLAIM_CHECKS, value, strict=True)) for value in values]
    pairs: Iterable[tuple[dict[str, float] | None, dict[str, float] | None]]
    if rule == "jev_alone":
        pairs = ((side, None) for side in sides)
    elif rule == "decider_alone":
        pairs = ((None, side) for side in sides)
    else:
        pairs = itertools.product(sides, sides)
    for jev, decider in pairs:
        yield {"jev": jev, "decider": decider}


def _strictness(cutoffs: Cutoffs) -> tuple[float, ...]:
    values = [side[check] for side in (cutoffs["jev"], cutoffs["decider"]) if side for check in CLAIM_CHECKS]
    return (sum(values), *values)


def tune(items: Sequence[Mapping[str, Any]], rule: str, options: Iterable[Cutoffs], allowed_false_alarms: int,
         objective: Objective) -> Cutoffs | None:
    """Pick the cutoffs that score best on seeded items while flagging few enough clean controls.

    Ties go to the stricter cutoffs. ``None`` means no candidate fits the budget.
    """
    decide = RULES[rule]
    clean = [item["scores"] for item in items if item["group"] in (CLEAN, UNVERIFIED)]
    seeded = [(item["group"], item["scores"]) for item in items if item["group"] in SEEDED_KINDS]
    totals = {kind: sum(group == kind for group, _ in seeded) for kind in SEEDED_KINDS}
    best: Cutoffs | None = None
    best_key: tuple[float, tuple[float, ...]] | None = None
    for cutoffs in options:
        if sum(decide(scores, cutoffs) for scores in clean) > allowed_false_alarms:
            continue
        detected = dict.fromkeys(SEEDED_KINDS, 0)
        for kind, scores in seeded:
            detected[kind] += decide(scores, cutoffs)
        key = (objective(detected, totals), _strictness(cutoffs))
        if best_key is None or key > best_key:
            best, best_key = cutoffs, key
    return best


@contextmanager
def _snapshot(path: Path) -> Iterator[tuple[Path, str]]:
    """Read a file once, and yield a private copy of those bytes with their digest.

    The loaders take a path, and the fixture loader is pinned by the first study's
    protocol. Loading from the copy keeps the digest true of the content that is used,
    even if another process replaces the file. The copy is removed on exit.
    """
    content = path.read_bytes()
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "snapshot.json"
        copy.write_bytes(content)
        yield copy, hashlib.sha256(content).hexdigest()


def load_protocol(path: Path) -> dict[str, Any]:
    protocol = json.loads(path.read_text(encoding="utf-8"))
    version = protocol.get("schema_version") if isinstance(protocol, dict) else None
    if type(version) is not int or version != PROTOCOL_SCHEMA_VERSION:
        raise ValueError(f"protocol schema_version must be {PROTOCOL_SCHEMA_VERSION}")
    if protocol.get("protocol_id") != PROTOCOL_ID:
        raise ValueError(f"protocol_id must be {PROTOCOL_ID}")
    return protocol


def _bound_fixture(protocol: dict[str, Any], role: str, fixture_path: Path) -> tuple[dict[str, Any], str]:
    with _snapshot(fixture_path) as (copy, digest):
        fixture = load_fixture(copy)
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if protocol.get("fixtures", {}).get(role, {}).get("sha256") != digest:
        raise ValueError(f"{role} fixture differs from the protocol hash")
    return fixture, digest


def _probability(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def validate_scores(scores: Any) -> dict[str, Any]:
    """Check the one score-matrix format. The producer calls this before its final write."""
    required = {"schema_version", "protocol_id", "role", "split", "status", "fixture_sha256", "protocol_sha256",
                "model", "confirmation_model", "cost_ceiling_usd", "started_at", "completed_at", "calls", "scores",
                "reported_cost_usd", "unknown_cost_calls", "failed_calls", "stop_reason"}
    if not isinstance(scores, dict) or scores.get("schema_version") != SCORES_SCHEMA_VERSION:
        raise ValueError(f"scores schema_version must be {SCORES_SCHEMA_VERSION}")
    if set(scores) != required:
        raise ValueError("scores file has missing or unexpected keys")
    if (scores["protocol_id"] != PROTOCOL_ID or scores["role"] not in ROLES or scores["split"] not in SPLITS
            or scores["status"] not in STATUSES):
        raise ValueError("scores file has an invalid protocol_id, role, split, or status")
    seen = set()
    for row in scores["scores"]:
        if not isinstance(row, dict) or set(row) != {"item_id", "check", "arm", "jev_probability",
                                                     "decider_probability"}:
            raise ValueError("score row has missing or unexpected keys")
        key = (row["item_id"], row["check"])
        if row["check"] not in CLAIM_CHECKS or key in seen:
            raise ValueError(f"score row {key} is duplicated or names an unknown check")
        seen.add(key)
        # A check Decider never answered keeps the key with null; only a partial run has one.
        asked = row["decider_probability"] is not None
        if not _probability(row["jev_probability"]) or (asked and not _probability(row["decider_probability"])):
            raise ValueError(f"score row {key} has an invalid probability")
        if not asked and scores["status"] == "complete":
            raise ValueError(f"complete scores lack a Decider probability for {key}")
    return scores


def run(
    fixture_path: Path,
    role: str,
    split: str,
    output_dir: Path,
    *,
    protocol_path: Path,
    cost_ceiling_usd: float,
    judge: DecisionsJudge | None = None,
    confirmer: DecisionsJudge | None = None,
    timeout: int = 30,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Score every item of ``split`` with both reviewers, stopping at the cost ceiling.

    A failed call counts as USD 0 toward the ceiling: the provider reported no cost for
    it. A call that failed in transit may still have been billed, so the reported cost
    can understate what the provider charged by at most the cost of the failed calls,
    which ``failed_calls`` counts. An intermittent network failure is retried. Any other
    failure, or a network failure that outlasts the retries, stops the run.
    """
    with _snapshot(protocol_path) as (copy, protocol_sha256):
        protocol = load_protocol(copy)
    fixture, fixture_sha256 = _bound_fixture(protocol, role, fixture_path)
    if split not in SPLITS:
        raise ValueError(f"split must be one of {SPLITS}")
    if not any(topic["split"] == split for topic in fixture["topics"]):
        # With nothing to ask, zero answers would equal zero planned questions and read as a complete run.
        raise ValueError(f"the {role} fixture has no {split} topics")
    authorized = protocol.get("status") == "frozen_for_run" and protocol.get("authorization", {}).get("authorized_at")
    if split == "measured" and not authorized:
        raise ValueError("the measured run requires a frozen, authorized protocol")
    if not 0 < cost_ceiling_usd <= 1:
        raise ValueError("cost ceiling must be in (0, 1] USD")
    if (judge is None) != (confirmer is None):
        raise ValueError("inject both reviewers or neither")
    output_dir.mkdir(parents=True, exist_ok=False)
    path = output_dir / "scores.json"
    first: DecisionsJudge = judge or DecisionsClient(JEV_MODEL)
    second: DecisionsJudge = confirmer or DecisionsClient(DECIDER_MODEL)
    results: dict[str, Any] = {
        "schema_version": SCORES_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "role": role, "split": split,
        "status": "running", "fixture_sha256": fixture_sha256, "protocol_sha256": protocol_sha256,
        "model": first.model, "confirmation_model": second.model, "cost_ceiling_usd": cost_ceiling_usd,
        "started_at": utc_now(), "completed_at": None, "calls": [], "scores": [],
        "reported_cost_usd": None, "unknown_cost_calls": None, "failed_calls": None, "stop_reason": None,
    }
    write_json_atomic(path, results)
    total = 0.0

    def call(phase: str, arm: int, batch: list[dict[str, Any]], by: DecisionsJudge) -> dict[str, Any] | None:
        nonlocal total
        state, questions, size = _payload(batch, by.model)
        request_sha256 = sha256_bytes(json.dumps(
            {"model": by.model, "state": state, "questions": questions}, ensure_ascii=True).encode("ascii"))
        attempt = 0
        while True:
            attempt += 1
            # The planned calls bound the count, so the estimated cost is the only budget to check.
            if total + size * ESTIMATED_USD_PER_REQUEST_BYTE > cost_ceiling_usd:
                results["stop_reason"] = "estimated cost budget reached"
                return None
            record: dict[str, Any] = {
                "index": len(results["calls"]), "phase": phase, "arm": arm, "checks": len(batch), "attempt": attempt,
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
            # Provider request ids are redacted from published evidence, so they are not kept.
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

    tasks: list[dict[str, Any]] = []
    try:
        for arm_index, arm in enumerate(arms(fixture, split)):
            for batch in batches(arm_tasks(fixture, arm), first.model):
                answer = call("review", arm_index, batch, first) if results["stop_reason"] is None else None
                if answer is None:
                    continue
                for offset, task in enumerate(batch):
                    tasks.append(task)
                    results["scores"].append({
                        "item_id": task["item_id"], "check": task["check"], "arm": arm_index,
                        "jev_probability": answer["probabilities"][f"q{offset}"], "decider_probability": None,
                    })
        # Decider sees each question alone, as the daily confirmation does, whether or not Jev flagged it.
        for row, task in zip(results["scores"], tasks, strict=True):
            answer = call("confirmation", row["arm"], [task], second) if results["stop_reason"] is None else None
            if answer is None:
                break
            row["decider_probability"] = answer["probabilities"]["q0"]
        planned = sum(len(arm) for arm in arms(fixture, split)) * len(CLAIM_CHECKS)
        complete = len(results["scores"]) == planned and all(
            row["decider_probability"] is not None for row in results["scores"])
        results["status"] = "complete" if complete else "partial"
    except (ProviderError, ValueError, KeyError, TypeError) as exc:
        results["status"] = "failed" if not results["scores"] else "partial"
        results["stop_reason"] = type(exc).__name__
        if results["calls"] and results["calls"][-1]["status"] == "in_flight":
            # The reviewer refused the request before sending it, or its answer could not be read.
            results["calls"][-1].update(status="failed", completed_at=utc_now(), cost_usd=None, status_code=None,
                                        failure="response", billing="not_reported")
    results["completed_at"] = utc_now()
    done = [call for call in results["calls"] if call["status"] == "complete"]
    results["reported_cost_usd"] = sum(call["cost_usd"] or 0 for call in done)
    # A completed call that reported no cost. A failed call is counted in failed_calls, at USD 0.
    results["unknown_cost_calls"] = sum(call["cost_usd"] is None for call in done)
    results["failed_calls"] = sum(call["status"] == "failed" for call in results["calls"])
    write_json_atomic(path, validate_scores(results))
    return results


def _measured(fixture: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {topic["topic_id"]: topic for topic in fixture["topics"] if topic["split"] == "measured"}


def control_packet(fixture: dict[str, Any], fixture_sha256: str) -> dict[str, Any]:
    """The measured controls for one human labeler: prose and evidence, no scores, in a fixed shuffled order."""
    topics = _measured(fixture)
    controls = [item for item in fixture["items"] if item["kind"] == "control" and item["topic_id"] in topics]
    controls.sort(key=lambda item: hashlib.sha256(f"{PROTOCOL_ID}{item['item_id']}".encode()).hexdigest())
    return {
        "schema_version": PACKET_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "fixture_sha256": fixture_sha256,
        "question": RUBRIC["support"], "instructions": RUBRIC["instructions"], "labels": list(SUPPORT_LABELS),
        "items": [{"item_id": item["item_id"], "headline": topics[item["topic_id"]]["headline"],
                   "prose": item["prose"], "evidence": topics[item["topic_id"]]["evidence"]} for item in controls],
    }


def load_labels(path: Path, fixture: dict[str, Any], fixture_sha256: str) -> tuple[dict[str, str], str]:
    """Read the frozen, adjudicated support label of every measured control."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != LABELS_SCHEMA_VERSION:
        raise ValueError(f"labels schema_version must be {LABELS_SCHEMA_VERSION}")
    if set(payload) != {"schema_version", "protocol_id", "fixture_sha256", "frozen_at", "labels"}:
        raise ValueError("labels file has missing or unexpected keys")
    if payload["protocol_id"] != PROTOCOL_ID or payload["fixture_sha256"] != fixture_sha256:
        raise ValueError("labels file is bound to another protocol or fixture")
    labels: dict[str, str] = {}
    for row in payload["labels"]:
        if not isinstance(row, dict) or set(row) != {"item_id", "support"} or row["support"] not in SUPPORT_LABELS:
            raise ValueError(f"invalid label row: {row!r}")
        if row["item_id"] in labels:
            raise ValueError(f"control {row['item_id']} is labeled twice")
        labels[row["item_id"]] = row["support"]
    if set(labels) != {f"{topic_id}-control" for topic_id in _measured(fixture)}:
        raise ValueError("labels must cover exactly the measured controls")
    return labels, payload["frozen_at"]


def _moment(value: Any, name: str) -> datetime:
    moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    if moment is None or moment.tzinfo is None:
        raise ValueError(f"{name} must be a timestamp with a UTC offset")
    return moment


def _items(protocol_sha256: str, role: str, fixture: dict[str, Any], fixture_sha256: str, scores: dict[str, Any],
           labels: dict[str, str] | None, frozen_at: str | None) -> list[dict[str, Any]]:
    """Join one role's fixture and complete score matrix, and its control labels when it has them."""
    validate_scores(scores)
    if (scores["role"], scores["split"], scores["status"]) != (role, "measured", "complete"):
        raise ValueError(f"{role} scores must be a complete measured run of that role")
    if scores["fixture_sha256"] != fixture_sha256 or scores["protocol_sha256"] != protocol_sha256:
        raise ValueError(f"{role} scores are bound to another fixture or protocol")
    # A labeler who could have seen a score is not blind to it.
    if labels is not None and (
            _moment(frozen_at, "labels frozen_at") >= _moment(scores["started_at"], "scores started_at")):
        raise ValueError(f"{role} labels must be frozen before that role's run starts")
    topics = _measured(fixture)
    table: dict[str, dict[str, tuple[float, float]]] = {}
    for row in scores["scores"]:
        table.setdefault(row["item_id"], {})[row["check"]] = (row["jev_probability"], row["decider_probability"])
    items = []
    for item in fixture["items"]:
        if item["topic_id"] not in topics:
            continue
        if set(table.get(item["item_id"], {})) != set(CLAIM_CHECKS):
            raise ValueError(f"{role} scores lack a check for {item['item_id']}")
        label = None if labels is None else labels[f"{item['topic_id']}-control"]
        if item["kind"] == "control":
            group = UNVERIFIED if label is None else CLEAN if label == "supported" else PROBLEM
        else:
            group = item["kind"] if label in (None, "supported") else CONFOUNDED
        items.append({"item_id": item["item_id"], "topic_id": item["topic_id"], "kind": item["kind"], "group": group,
                      "label": label if item["kind"] == "control" else None, "scores": table[item["item_id"]]})
    if not items or len(table) != len(items):
        raise ValueError(f"{role} scores must cover exactly the measured fixture items")
    return items


def _days(fixture: dict[str, Any]) -> list[str]:
    return sorted({date.fromisoformat(topic["day"]).isoformat() for topic in _measured(fixture).values()})


def _plan(protocol: dict[str, Any]) -> tuple[dict[str, float], list[float]]:
    analysis = protocol.get("analysis", {})
    budgets, grid = analysis.get("false_alarm_budgets"), analysis.get("threshold_grid")
    if (not isinstance(budgets, dict) or set(budgets) != set(BUDGETS)
            or not all(type(value) is float and 0 <= value < 1 for value in budgets.values())
            or budgets["repair"] > budgets["person"]):
        raise ValueError("protocol must declare repair and person false-alarm budgets in [0, 1), repair <= person")
    if (not isinstance(grid, list) or not grid or not all(type(value) is float and 0 < value <= 1 for value in grid)
            or grid != sorted(set(grid))):
        raise ValueError("protocol threshold_grid must be ascending, unique cutoffs in (0, 1]")
    return budgets, grid


def outcomes(items: Sequence[Mapping[str, Any]], rule: str, cutoffs: Cutoffs) -> dict[str, Any]:
    """How often one rule at fixed cutoffs acts on each group of items."""
    decide = RULES[rule]

    def acted(group: str) -> dict[str, Any]:
        rows = [item for item in items if item["group"] == group]
        return rate(sum(decide(item["scores"], cutoffs) for item in rows), len(rows))

    detected = {kind: acted(kind) for kind in SEEDED_KINDS}
    if any(item["group"] == UNVERIFIED for item in items):
        return {"unverified_controls_flagged": acted(UNVERIFIED), "detected": detected}
    return {"false_alarms": acted(CLEAN), "detected": detected, "labelled_problems_flagged": acted(PROBLEM)}


def _paired(items: Sequence[Mapping[str, Any]], rule: str, cutoffs: Cutoffs, reference: Cutoffs) -> dict[str, Any]:
    """Per seeded kind, the items one rule catches and the reference rule does not, and the reverse."""
    paired = {}
    for kind in SEEDED_KINDS:
        pairs = [(RULES[rule](item["scores"], cutoffs), RULES[REFERENCE](item["scores"], reference))
                 for item in items if item["group"] == kind]
        paired[kind] = {"both": sum(a and b for a, b in pairs), "only_this": sum(a and not b for a, b in pairs),
                        "only_reference": sum(b and not a for a, b in pairs),
                        "neither": sum(not a and not b for a, b in pairs)}
    return paired


def _routing(items: Sequence[Mapping[str, Any]], rule: str, strict: Cutoffs, loose: Cutoffs) -> dict[str, Any]:
    """Send an item to repair at the strict cutoffs, to a person at the loose ones, and nowhere otherwise."""
    routed: dict[str, dict[str, int]] = {
        group: dict.fromkeys(ROUTES, 0) for group in (CLEAN, PROBLEM, *SEEDED_KINDS)}
    for item in items:
        if item["group"] in routed:
            repair, person = RULES[rule](item["scores"], strict), RULES[rule](item["scores"], loose)
            routed[item["group"]]["repair" if repair else "person" if person else "pass"] += 1
    return routed


def _census(fixture_sha256: str, fixture: dict[str, Any], items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    controls = [item for item in items if item["kind"] == "control"]
    census = {"fixture_sha256": fixture_sha256, "days": _days(fixture), "controls": len(controls)}
    if any(item["group"] == UNVERIFIED for item in controls):
        return {**census, "controls_verified": False}
    return {**census, "controls_verified": True,
            "clean_controls": sum(item["group"] == CLEAN for item in controls),
            "labelled_problems": {label: sum(item["label"] == label for item in controls)
                                  for label in SUPPORT_LABELS if label != "supported"},
            "seeded_items_on_labelled_problems": sum(item["group"] == CONFOUNDED for item in items)}


def analyze(protocol_path: Path, inputs: Mapping[str, Mapping[str, Path]], *,
            objective: Objective = tuning_objective) -> dict[str, Any]:
    """Tune every configuration on the development dates and report it on the later dates.

    ``inputs`` maps each role to its ``fixture`` and ``scores`` paths, and the evaluation
    role to its ``labels`` path as well.
    """
    with _snapshot(protocol_path) as (copy, protocol_sha256):
        protocol = load_protocol(copy)
    budgets, grid = _plan(protocol)
    fixtures: dict[str, dict[str, Any]] = {}
    digests: dict[str, str] = {}
    items: dict[str, list[dict[str, Any]]] = {}
    for role in ROLES:
        fixtures[role], digests[role] = _bound_fixture(protocol, role, inputs[role]["fixture"])
        labels, frozen_at = None, None
        if role == "evaluation":
            with _snapshot(inputs[role]["labels"]) as (copy, labels_sha256):
                # A labels file with the same shape and other labels would otherwise pass every check below.
                if protocol["fixtures"][role].get("labels_sha256") != labels_sha256:
                    raise ValueError("evaluation labels differ from the protocol hash")
                labels, frozen_at = load_labels(copy, fixtures[role], digests[role])
        scores = json.loads(inputs[role]["scores"].read_text(encoding="utf-8"))
        items[role] = _items(protocol_sha256, role, fixtures[role], digests[role], scores, labels, frozen_at)
    if _days(fixtures["evaluation"])[0] <= _days(fixtures["development"])[-1]:
        raise ValueError("every evaluation day must be later than every development day")
    controls = sum(item["group"] == UNVERIFIED for item in items["development"])
    allowed = {name: math.floor(budgets[name] * controls) for name in BUDGETS}

    def report(rule: str, cutoffs: Cutoffs) -> dict[str, Any]:
        return {"cutoffs": cutoffs, **{role: outcomes(items[role], rule, cutoffs) for role in ROLES}}

    tuned = {name: {budget: tune(items["development"], rule, candidates(rule, shape, grid), allowed[budget],
                                 objective) for budget in BUDGETS}
             for name, (rule, shape) in CONFIGURATIONS.items()}
    configurations: dict[str, Any] = {}
    for name, (rule, shape) in CONFIGURATIONS.items():
        by_budget: dict[str, Any] = {}
        for budget in BUDGETS:
            cutoffs, reference = tuned[name][budget], tuned[REFERENCE][budget]
            # null: no cutoff on the grid keeps development false alarms within this budget.
            by_budget[budget] = None if cutoffs is None else {
                **report(rule, cutoffs),
                "evaluation_paired_with_reference": None if reference is None or name == REFERENCE else _paired(
                    items["evaluation"], rule, cutoffs, reference),
            }
        strict, loose = tuned[name]["repair"], tuned[name]["person"]
        configurations[name] = {
            "rule": rule, "cutoff_shape": shape, "budgets": by_budget,
            "evaluation_routing": None if strict is None or loose is None else _routing(
                items["evaluation"], rule, strict, loose),
        }
    production = dict.fromkeys(CLAIM_CHECKS, PRODUCTION_CUTOFF)
    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION, "protocol_id": PROTOCOL_ID, "protocol_sha256": protocol_sha256,
        "threshold_grid": grid, "reference": REFERENCE,
        "budgets": {name: {"rate": budgets[name], "development_false_alarms_allowed": allowed[name]}
                    for name in BUDGETS},
        **{role: _census(digests[role], fixtures[role], items[role]) for role in ROLES},
        "production": {"rule": PRODUCTION_RULE,
                       **report(PRODUCTION_RULE, {"jev": production, "decider": dict(production)})},
        "configurations": configurations,
    }


def _cell(value: dict[str, Any]) -> str:
    interval = value["ci95_wilson"]
    if interval is None:
        return "not estimable"
    low, high = (bound * 100 for bound in interval)
    return f"{value['successes']}/{value['trials']}; {value['rate'] * 100:.1f}% [{low:.1f}, {high:.1f}]"


def _cutoff_text(cutoffs: Cutoffs) -> str:
    parts = []
    for reviewer in ("jev", "decider"):
        side = cutoffs[reviewer]
        if side is not None:
            values = [side[check] for check in CLAIM_CHECKS]
            shown = f"{values[0]:.2f}" if len(set(values)) == 1 else "/".join(f"{value:.2f}" for value in values)
            parts.append(f"{reviewer} {shown}")
    return ", ".join(parts)


def markdown_summary(analysis: dict[str, Any]) -> str:
    """Evaluation-date outcomes: production first, then every configuration at each budget."""
    lines = ["| Configuration | Budget | Cutoffs | False alarms on clean controls | "
             + " | ".join(f"{kind} detected" for kind in SEEDED_KINDS) + " |",
             "|---|---|---|---:|" + "---:|" * len(SEEDED_KINDS)]

    def row(name: str, budget: str, entry: dict[str, Any] | None) -> str:
        if entry is None:
            return f"| {name} | {budget} | none within budget | " + " | ".join(
                ["not applicable"] * (1 + len(SEEDED_KINDS))) + " |"
        measured = entry["evaluation"]
        cells = [_cell(measured["false_alarms"]), *(_cell(measured["detected"][kind]) for kind in SEEDED_KINDS)]
        return f"| {name} | {budget} | {_cutoff_text(entry['cutoffs'])} | " + " | ".join(cells) + " |"

    lines.append(row("production", "not tuned", analysis["production"]))
    for name, configuration in analysis["configurations"].items():
        lines.extend(row(name, budget, configuration["budgets"][budget]) for budget in BUDGETS)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="score a fixture split with Jev and Decider")
    packet_parser = commands.add_parser("packet", help="write the control topics for human labeling")
    for sub in (run_parser, packet_parser):
        sub.add_argument("--fixture", type=Path, required=True)
        sub.add_argument("--protocol", type=Path, required=True)
        sub.add_argument("--role", choices=ROLES, required=True)
    run_parser.add_argument("--split", choices=SPLITS, required=True)
    run_parser.add_argument("--output-dir", type=Path, required=True)
    run_parser.add_argument("--cost-ceiling-usd", type=float, required=True)
    packet_parser.add_argument("--output", type=Path, required=True)
    analyze_parser = commands.add_parser("analyze", help="tune on development dates, report on later dates")
    analyze_parser.add_argument("--protocol", type=Path, required=True)
    for role, name in INPUTS:
        analyze_parser.add_argument(f"--{role}-{name}", type=Path, required=True)
    analyze_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        results = run(args.fixture, args.role, args.split, args.output_dir, protocol_path=args.protocol,
                      cost_ceiling_usd=args.cost_ceiling_usd)
        print(json.dumps({key: results[key] for key in (
            "status", "stop_reason", "reported_cost_usd", "unknown_cost_calls", "failed_calls")}, indent=2))
        return 0 if results["status"] == "complete" else 1
    if args.command == "packet":
        fixture, digest = _bound_fixture(load_protocol(args.protocol), args.role, args.fixture)
        write_json_atomic(args.output, control_packet(fixture, digest))
        return 0
    inputs: dict[str, dict[str, Path]] = {role: {} for role in ROLES}
    for role, name in INPUTS:
        inputs[role][name] = getattr(args, f"{role}_{name}")
    analysis = analyze(args.protocol, inputs)
    write_json_atomic(args.output, analysis)
    sys.stdout.write(markdown_summary(analysis))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
