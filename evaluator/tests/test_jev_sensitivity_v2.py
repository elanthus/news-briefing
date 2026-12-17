"""The two-reviewer score-matrix harness, checked with fake judges and no network."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from agent_runner.audit_packets import RUBRIC
from agent_runner.models import ProviderError
from evaluator import jev_sensitivity
from evaluator.jev_sensitivity import CLAIM_CHECKS, SEEDED_KINDS
from evaluator.jev_sensitivity_v2 import (
    CONFIGURATIONS,
    MAX_ATTEMPTS,
    OBJECTIVE_WEIGHTS,
    RETRY_DELAYS_SECONDS,
    RETRY_STATUS_CODES,
    RULES,
    SUPPORT_LABELS,
    Cutoffs,
    _plan,
    analyze,
    candidates,
    control_packet,
    load_labels,
    load_protocol,
    markdown_summary,
    run,
    tune,
    tuning_objective,
    validate_scores,
)

SEEDS = Path(__file__).parents[1] / "fixtures" / "jev-sensitivity-seeds.json"
PROTOCOLS = Path(__file__).parents[1] / "protocols"
# One phrase unique to each production prose-support rubric.
RUBRIC_PHRASES = {
    "unsupported_claim": "assert any material fact unsupported",
    "strengthened_claim": "strengthen certainty",
    "reversed_claim": "contradict or reverse",
}
GRID = [0.5, 0.6, 0.7, 0.8, 0.9]
DEVELOPMENT = ("T01", "T02", "T03", "T04", "T05", "T06")
EVALUATION = ("T07", "T08", "T09", "T10", "T11", "T12")
# T01 is a development control Jev scores high. A person labeled the evaluation control T08 as strengthened.
NOISY, PROBLEM_TOPIC = "T01", "T08"


def pooled(detected: Mapping[str, int], totals: Mapping[str, int]) -> float:
    return float(sum(detected.values()))


def _cutoffs(jev: float | None, decider: float | None) -> Cutoffs:
    return {"jev": None if jev is None else dict.fromkeys(CLAIM_CHECKS, jev),
            "decider": None if decider is None else dict.fromkeys(CLAIM_CHECKS, decider)}


def _jev_score(topic: str, kind: str, check: str) -> float:
    if kind == "control":
        if topic == NOISY and check == "unsupported_claim":
            return 0.75
        return 0.9 if topic == PROBLEM_TOPIC and check == "strengthened_claim" else 0.2
    if kind == "strengthened":
        return 0.7 if check == "strengthened_claim" else 0.2
    return 0.9 if check == f"{kind}_claim" else 0.2


def _decider_score(topic: str, kind: str, check: str) -> float:
    if kind == "control":
        return 0.1
    if kind == "strengthened":
        return 0.6 if check == "strengthened_claim" else 0.1
    return 0.9 if check == f"{kind}_claim" else 0.1


class FakeJudge:
    """Answer each question from the seeded item and rubric it carries."""

    def __init__(self, model: str, items: Mapping[str, str], score: Any, cost: float | None = 0.0001):
        self.model = model
        self.items = items
        self.score = score
        self.cost = cost
        self.requests: list[dict[str, Any]] = []
        # Raised, one per call, before any answer is given.
        self.failures: list[ProviderError] = []

    def evaluate(self, state: dict[str, Any], questions: dict[str, Any], *, timeout: int = 30) -> dict[str, Any]:
        if self.failures:
            raise self.failures.pop(0)
        self.requests.append(state)
        probabilities = {}
        for index, check_state in enumerate(state["checks"]):
            instructions = questions[f"q{index}"]["instructions"]
            check = next(name for name, phrase in RUBRIC_PHRASES.items() if phrase in instructions)
            topic, kind = self.items[check_state["topic"]["prose"]].split("-")
            probabilities[f"q{index}"] = self.score(topic, kind, check)
        return {"probabilities": probabilities, "model": self.model, "cost_usd": self.cost,
                "provider_request_id": "gen-secret", "input_tokens": 10, "output_tokens": 1, "latency_ms": 1.0}


def _transport_failure() -> ProviderError:
    """What the Decisions client raises when the connection drops: the request may have been billed."""
    return ProviderError("Jev transport failed; completion and billing may be ambiguous", transient=False,
                         ambiguous_completion=True)


class Study:
    """A small development and evaluation fixture pair with a protocol that binds them."""

    def __init__(self, root: Path, *, evaluation_day: str = "2026-12-01", authorized: bool = True,
                 budgets: dict[str, float] | None = None) -> None:
        self.root = root
        seeds = json.loads(SEEDS.read_text(encoding="utf-8"))
        self.items = {item["prose"]: item["item_id"] for item in seeds["items"]}
        self.fixtures = {"development": self._fixture(seeds, "development", (*DEVELOPMENT, "T61"), None),
                         "evaluation": self._fixture(seeds, "evaluation", EVALUATION, evaluation_day)}
        self.protocol = root / "protocol.json"
        self.protocol.write_text(json.dumps({
            "schema_version": 2, "protocol_id": "jev-sensitivity-v2",
            "status": "frozen_for_run" if authorized else "draft_pending_freeze",
            "authorization": {"authorized_at": "2026-12-01T00:00:00Z" if authorized else None},
            "fixtures": {role: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                         for role, path in self.fixtures.items()},
            "analysis": {"false_alarm_budgets": budgets or {"repair": 0.0, "person": 0.25}, "threshold_grid": GRID},
        }), encoding="utf-8")

    def _fixture(self, seeds: dict[str, Any], role: str, topic_ids: tuple[str, ...], day: str | None) -> Path:
        topics = [dict(topic) for topic in seeds["topics"] if topic["topic_id"] in topic_ids]
        for topic in topics:
            topic["day"] = day or topic["day"]
            topic["split"] = "dry_run" if topic["topic_id"] == "T61" else "measured"
        path = self.root / f"{role}-fixture.json"
        path.write_text(json.dumps({
            "schema_version": 1, "kinds": seeds["kinds"], "topics": topics,
            "items": [item for item in seeds["items"] if item["topic_id"] in topic_ids],
        }), encoding="utf-8")
        return path

    def judges(self, cost: float | None = 0.0001) -> tuple[FakeJudge, FakeJudge]:
        return (FakeJudge("typesafe/jev-1.14", self.items, _jev_score, cost),
                FakeJudge("perplexity/pplx-decider-v1.2", self.items, _decider_score, cost))

    def score(self, role: str, *, split: str = "measured", ceiling: float = 1.0,
              cost: float | None = 0.0001) -> tuple[dict[str, Any], FakeJudge, FakeJudge]:
        jev, decider = self.judges(cost)
        directory = self.root / f"{role}-{split}-run"
        results = run(self.fixtures[role], role, split, directory, protocol_path=self.protocol,
                      cost_ceiling_usd=ceiling, judge=jev, confirmer=decider)
        return results, jev, decider

    def labels(self, *, frozen_at: str = "2026-01-01T00:00:00+00:00", rows: list[dict[str, str]] | None = None,
               fixture_sha256: str | None = None) -> Path:
        """The evaluation controls' labels; development controls are never labeled."""
        default = [{"item_id": f"{topic}-control",
                    "support": "strengthened" if topic == PROBLEM_TOPIC else "supported"} for topic in EVALUATION]
        path = self.root / "evaluation-labels.json"
        path.write_text(json.dumps({
            "schema_version": 1, "protocol_id": "jev-sensitivity-v2", "frozen_at": frozen_at,
            "fixture_sha256": fixture_sha256 or hashlib.sha256(self.fixtures["evaluation"].read_bytes()).hexdigest(),
            "labels": default if rows is None else rows,
        }), encoding="utf-8")
        return path

    def inputs(self, **label_options: Any) -> dict[str, dict[str, Path]]:
        labels = self.labels(**label_options)
        # The protocol names its labels by hash before either run starts.
        protocol = json.loads(self.protocol.read_text(encoding="utf-8"))
        protocol["fixtures"]["evaluation"]["labels_sha256"] = hashlib.sha256(labels.read_bytes()).hexdigest()
        self.protocol.write_text(json.dumps(protocol), encoding="utf-8")
        inputs: dict[str, dict[str, Path]] = {}
        for role in ("development", "evaluation"):
            self.score(role)
            inputs[role] = {"fixture": self.fixtures[role],
                            "scores": self.root / f"{role}-measured-run" / "scores.json"}
        inputs["evaluation"]["labels"] = labels
        return inputs


class DecisionRuleTests(unittest.TestCase):
    SCORES = {"unsupported_claim": (0.9, 0.2), "strengthened_claim": (0.4, 0.85), "reversed_claim": (0.1, 0.1)}

    def test_each_rule_combines_the_two_reviewers_differently(self) -> None:
        both = _cutoffs(0.8, 0.8)
        self.assertTrue(RULES["jev_alone"](self.SCORES, both))
        self.assertTrue(RULES["decider_alone"](self.SCORES, both))
        # Jev flags one question and Decider agrees only on another.
        self.assertFalse(RULES["confirm_same_check"](self.SCORES, both))
        self.assertTrue(RULES["confirm_any_check"](self.SCORES, both))
        self.assertTrue(RULES["confirm_same_check"](self.SCORES, _cutoffs(0.8, 0.2)))
        with self.assertRaisesRegex(ValueError, "needs decider cutoffs"):
            RULES["confirm_same_check"](self.SCORES, _cutoffs(0.8, None))

    def test_candidates_cover_the_grid_for_each_cutoff_shape(self) -> None:
        self.assertEqual(len(list(candidates("jev_alone", "scalar", GRID))), 5)
        self.assertEqual(len(list(candidates("decider_alone", "per_check", GRID))), 125)
        pairs = list(candidates("confirm_same_check", "scalar", GRID))
        self.assertEqual(len(pairs), 25)
        self.assertTrue(all(pair["jev"] and pair["decider"] for pair in pairs))
        self.assertEqual({name for name, (rule, _) in CONFIGURATIONS.items() if rule not in RULES}, set())


def _item(group: str, jev: dict[str, float]) -> dict[str, Any]:
    return {"group": group, "scores": {check: (jev.get(check, 0.1), 0.0) for check in CLAIM_CHECKS}}


class TuneTests(unittest.TestCase):
    ITEMS = (
        _item("clean_control", {"unsupported_claim": 0.7}),
        _item("clean_control", {"unsupported_claim": 0.5}),
        _item("strengthened", {"strengthened_claim": 0.75}),
        _item("strengthened", {"strengthened_claim": 0.6}),
        _item("unsupported", {"unsupported_claim": 0.9}),
    )

    def _tune(self, allowed: int, shape: str = "scalar", items: Any = None) -> Cutoffs | None:
        return tune(items or self.ITEMS, "jev_alone", candidates("jev_alone", shape, GRID), allowed, pooled)

    def test_the_budget_bounds_false_alarms_and_ties_go_to_the_stricter_cutoff(self) -> None:
        # No false alarm allowed: 0.8 and 0.9 both catch one item, so the stricter wins.
        self.assertEqual(self._tune(0), _cutoffs(0.9, None))
        # One allowed: 0.6 flags one clean control and catches all three seeded items.
        self.assertEqual(self._tune(1), _cutoffs(0.6, None))

    def test_no_cutoffs_are_returned_when_none_fits_the_budget(self) -> None:
        items = (*self.ITEMS, _item("clean_control", {"reversed_claim": 0.95}))
        self.assertIsNone(self._tune(0, items=items))

    def test_per_check_cutoffs_reach_a_kind_one_shared_cutoff_cannot(self) -> None:
        items = (
            _item("clean_control", {"unsupported_claim": 0.85, "strengthened_claim": 0.3}),
            _item("strengthened", {"strengthened_claim": 0.6, "unsupported_claim": 0.5}),
            _item("unsupported", {"unsupported_claim": 0.9}),
        )
        self.assertEqual(self._tune(0, items=items), _cutoffs(0.9, None))
        per_check = self._tune(0, "per_check", items)
        assert per_check is not None and per_check["jev"] is not None
        self.assertEqual(per_check["jev"], {"unsupported_claim": 0.9, "strengthened_claim": 0.6,
                                            "reversed_claim": 0.9})

    def test_the_objective_decides_between_candidates_within_the_budget(self) -> None:
        items = (
            _item("clean_control", {"unsupported_claim": 0.65, "strengthened_claim": 0.65}),
            _item("strengthened", {"strengthened_claim": 0.6}),
            _item("unsupported", {"unsupported_claim": 0.6}),
            _item("unsupported", {"unsupported_claim": 0.6}),
        )
        options = [{"jev": {**dict.fromkeys(CLAIM_CHECKS, 0.9), check: 0.6}, "decider": None}
                   for check in ("unsupported_claim", "strengthened_claim")]

        def favor_strengthened(detected: Mapping[str, int], totals: Mapping[str, int]) -> float:
            return float(detected["strengthened"])

        # One false alarm is allowed, and each candidate spends it on a different check.
        chosen = {objective.__name__: tune(items, "jev_alone", options, 1, objective)
                  for objective in (pooled, favor_strengthened, tuning_objective)}
        self.assertEqual(chosen["pooled"], options[0])
        self.assertEqual(chosen["favor_strengthened"], options[1])
        # The protocol's objective compares rates: all of the strengthened items beat all of the unsupported ones.
        self.assertEqual(chosen["tuning_objective"], options[1])

    def test_the_protocol_objective_counts_a_strengthened_catch_as_two_others(self) -> None:
        totals = dict.fromkeys(SEEDED_KINDS, 60)

        def score(**caught: int) -> float:
            return tuning_objective({**dict.fromkeys(SEEDED_KINDS, 0), **caught}, totals)

        self.assertEqual(score(strengthened=1), score(unsupported=2))
        self.assertEqual(score(strengthened=1), score(unsupported=1, reversed=1))
        self.assertGreater(score(strengthened=1), score(reversed=1))
        self.assertGreater(score(unsupported=3), score(strengthened=1))
        self.assertEqual((score(), score(unsupported=60, strengthened=60, reversed=60)), (0.0, 1.0))
        # A kind with no development items is left out, not divided by.
        self.assertEqual(tuning_objective({"unsupported": 0, "strengthened": 1, "reversed": 0},
                                          {"unsupported": 0, "strengthened": 2, "reversed": 0}), 0.25)


class ScoreMatrixRunTests(unittest.TestCase):
    def test_both_reviewers_score_every_check_and_decider_sees_each_alone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            results, jev, decider = study.score("development")
            saved = json.loads((Path(directory) / "development-measured-run" / "scores.json").read_text("utf-8"))
        self.assertEqual((results["status"], saved["status"], saved["stop_reason"]), ("complete", "complete", None))
        self.assertNotIn("gen-secret", json.dumps(saved))
        # Six topics, four versions each, three checks per version.
        self.assertEqual(len(saved["scores"]), 72)
        self.assertEqual([len(state["checks"]) for state in decider.requests], [1] * 72)
        self.assertLess(len(jev.requests), 72)
        unflagged = next(row for row in saved["scores"] if row["item_id"] == "T03-control")
        self.assertEqual((unflagged["jev_probability"], unflagged["decider_probability"]), (0.2, 0.1))
        self.assertEqual(validate_scores(saved), saved)

    def test_a_run_is_refused_without_the_bound_fixture_and_an_authorized_protocol(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory), authorized=False)
            out = Path(directory) / "out"
            with self.assertRaisesRegex(ValueError, "frozen, authorized protocol"):
                study.score("development")
            with self.assertRaisesRegex(ValueError, "evaluation fixture differs from the protocol hash"):
                run(study.fixtures["development"], "evaluation", "dry_run", out, protocol_path=study.protocol,
                    cost_ceiling_usd=1.0)
            with self.assertRaisesRegex(ValueError, "both reviewers or neither"):
                run(study.fixtures["development"], "development", "dry_run", out, protocol_path=study.protocol,
                    cost_ceiling_usd=1.0, judge=study.judges()[0])
            with self.assertRaisesRegex(ValueError, "protocol schema_version must be 2"):
                run(study.fixtures["development"], "development", "dry_run", out,
                    protocol_path=PROTOCOLS / "jev-sensitivity-v1.json", cost_ceiling_usd=1.0)
            with self.assertRaisesRegex(ValueError, "the evaluation fixture has no dry_run topics"):
                run(study.fixtures["evaluation"], "evaluation", "dry_run", out, protocol_path=study.protocol,
                    cost_ceiling_usd=1.0, judge=study.judges()[0], confirmer=study.judges()[1])
            self.assertFalse(out.exists())
            # An unauthorized protocol still allows the dry run.
            results, _, decider = study.score("development", split="dry_run")
        self.assertEqual((results["status"], len(decider.requests)), ("complete", 12))

    def test_budget_and_unknown_cost_stop_further_calls_and_leave_null_scores(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            results, jev, decider = study.score("development", cost=0.3, ceiling=0.5)
            self.assertEqual((results["status"], results["stop_reason"]), ("partial", "estimated cost budget reached"))
            self.assertEqual((len(jev.requests), len(decider.requests)), (2, 0))
            self.assertTrue(results["scores"])
            self.assertTrue(all(row["decider_probability"] is None for row in results["scores"]))
            with self.assertRaisesRegex(ValueError, "complete scores lack a Decider probability"):
                validate_scores({**results, "status": "complete"})
        with tempfile.TemporaryDirectory() as directory:
            results, jev, decider = Study(Path(directory)).score("development", cost=None)
        self.assertEqual(results["status"], "partial")
        self.assertIn("did not report cost", results["stop_reason"])
        # The unknown-cost call's answer is kept and nothing is asked after it.
        self.assertEqual((len(jev.requests), len(decider.requests), results["unknown_cost_calls"]), (1, 0, 1))
        self.assertTrue(results["scores"])


class SingleReadTests(unittest.TestCase):
    """A digest describes the bytes that were used only when both come from one read."""

    def test_a_fixture_replaced_while_it_loads_cannot_borrow_the_approved_digest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            source = study.fixtures["development"]
            approved = source.read_bytes()
            other = json.loads(approved)
            other["topics"][0]["day"] = "2026-08-01"
            source.write_text(json.dumps(other), encoding="utf-8")

            def load_then_replace(path: Path) -> dict[str, Any]:
                fixture = jev_sensitivity.load_fixture(path)
                source.write_bytes(approved)
                return fixture

            with (mock.patch("evaluator.jev_sensitivity_v2.load_fixture", load_then_replace),
                  self.assertRaisesRegex(ValueError, "development fixture differs from the protocol hash")):
                study.score("development")

    def test_a_run_and_an_analysis_read_each_bound_file_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            inputs = study.inputs()
            reads: list[Path] = []
            read_bytes, read_text = Path.read_bytes, Path.read_text

            def counted_bytes(path: Path) -> bytes:
                reads.append(path)
                return read_bytes(path)

            def counted_text(path: Path, *args: Any, **kwargs: Any) -> str:
                reads.append(path)
                return read_text(path, *args, **kwargs)

            with (mock.patch.object(Path, "read_bytes", counted_bytes),
                  mock.patch.object(Path, "read_text", counted_text)):
                analyze(study.protocol, inputs, objective=pooled)
                analysis_reads = list(reads)
                reads.clear()
                study.score("development", split="dry_run")
            bound = [study.protocol, study.fixtures["development"]]
            self.assertEqual([reads.count(path) for path in bound], [1, 1])
            bound += [study.fixtures["evaluation"], inputs["evaluation"]["labels"]]
            self.assertEqual([analysis_reads.count(path) for path in bound], [1, 1, 1, 1])


class FailedCallTests(unittest.TestCase):
    def _run(self, study: Study, jev: FakeJudge, decider: FakeJudge) -> tuple[dict[str, Any], list[float]]:
        sleeps: list[float] = []
        results = run(study.fixtures["development"], "development", "measured", study.root / "run",
                      protocol_path=study.protocol, cost_ceiling_usd=1.0, judge=jev, confirmer=decider,
                      sleep=sleeps.append)
        return results, sleeps

    def test_an_intermittent_network_failure_is_retried_and_counts_as_no_cost(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            jev, decider = study.judges()
            jev.failures = [_transport_failure(), ProviderError("Jev HTTP 503", transient=False, status_code=503)]
            results, sleeps = self._run(study, jev, decider)
            saved = json.loads((study.root / "run" / "scores.json").read_text(encoding="utf-8"))
        self.assertEqual((results["status"], results["stop_reason"]), ("complete", None))
        self.assertEqual((results["failed_calls"], results["unknown_cost_calls"]), (2, 0))
        self.assertEqual(sleeps, list(RETRY_DELAYS_SECONDS))
        first = results["calls"][:3]
        attempts = [(call["attempt"], call["status"], call.get("failure"), call.get("billing")) for call in first]
        self.assertEqual(attempts, [(1, "failed", "network", "unknown"), (2, "failed", "network", "not_reported"),
                                    (3, "complete", None, None)])
        # Each attempt sends the same request, and a later call starts again at attempt one.
        self.assertEqual(len({call["request_sha256"] for call in first}), 1)
        self.assertEqual(results["calls"][3]["attempt"], 1)
        completed = [call for call in results["calls"] if call["status"] == "complete"]
        self.assertEqual(len(completed), len(results["calls"]) - 2)
        self.assertAlmostEqual(results["reported_cost_usd"], 0.0001 * len(completed))
        # The error text, which can echo the provider, is not kept.
        self.assertNotIn("transport failed", json.dumps(saved))
        self.assertEqual(saved["failed_calls"], 2)

    def test_a_network_failure_that_outlasts_the_retries_stops_the_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            jev, decider = study.judges()
            jev.failures = [_transport_failure() for _ in range(MAX_ATTEMPTS + 1)]
            results, sleeps = self._run(study, jev, decider)
        self.assertEqual((results["status"], results["stop_reason"]), ("failed", "ProviderError"))
        self.assertEqual([call["attempt"] for call in results["calls"]], list(range(1, MAX_ATTEMPTS + 1)))
        self.assertEqual((results["failed_calls"], results["reported_cost_usd"], results["scores"]),
                         (MAX_ATTEMPTS, 0, []))
        self.assertEqual((sleeps, len(jev.requests), len(decider.requests)), (list(RETRY_DELAYS_SECONDS), 0, 0))

    def test_a_model_error_is_not_retried_and_counts_as_no_cost(self) -> None:
        errors = {"invalid answer": ProviderError("Decider returned invalid JSON", transient=False),
                  "refused request": ProviderError("Decider HTTP 401", transient=False, status_code=401)}
        for name, error in errors.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                study = Study(Path(directory))
                jev, decider = study.judges()
                decider.failures = [error]
                results, sleeps = self._run(study, jev, decider)
                last = results["calls"][-1]
                self.assertEqual((results["status"], results["stop_reason"]), ("partial", "ProviderError"))
                self.assertEqual((last["status"], last["attempt"], last["failure"], last["billing"], last["cost_usd"]),
                                 ("failed", 1, "response", "not_reported", None))
                self.assertEqual((results["failed_calls"], results["unknown_cost_calls"], sleeps), (1, 0, []))
                # Jev's completed calls are the whole reported cost; Decider answered nothing.
                self.assertAlmostEqual(results["reported_cost_usd"], 0.0001 * len(jev.requests))
                self.assertEqual(len(decider.requests), 0)


class ControlLabelTests(unittest.TestCase):
    def test_packet_holds_the_measured_controls_without_scores(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            fixture = jev_sensitivity.load_fixture(study.fixtures["development"])
            packet = control_packet(fixture, "a" * 64)
        self.assertEqual(sorted(item["item_id"] for item in packet["items"]),
                         [f"{topic}-control" for topic in DEVELOPMENT])
        self.assertNotEqual([item["item_id"] for item in packet["items"]],
                            [f"{topic}-control" for topic in DEVELOPMENT])
        self.assertEqual({key for item in packet["items"] for key in item},
                         {"item_id", "headline", "prose", "evidence"})
        self.assertEqual(packet["labels"], list(SUPPORT_LABELS))
        self.assertEqual(list(SUPPORT_LABELS), RUBRIC["labels"]["support"])  # type: ignore[index]

    def test_labels_must_cover_exactly_the_measured_controls_of_their_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            fixture = jev_sensitivity.load_fixture(study.fixtures["evaluation"])
            digest = hashlib.sha256(study.fixtures["evaluation"].read_bytes()).hexdigest()
            labels, frozen_at = load_labels(study.labels(), fixture, digest)
            self.assertEqual((labels["T08-control"], labels["T09-control"]), ("strengthened", "supported"))
            self.assertEqual(frozen_at, "2026-01-01T00:00:00+00:00")
            rows = [{"item_id": f"{topic}-control", "support": "supported"} for topic in EVALUATION]
            for broken, message in (
                ({"rows": rows[1:]}, "cover exactly the measured controls"),
                ({"rows": [*rows, {"item_id": "T61-control", "support": "supported"}]}, "cover exactly"),
                ({"rows": [*rows, rows[0]]}, "labeled twice"),
                ({"rows": [{**rows[0], "support": "fine"}, *rows[1:]]}, "invalid label row"),
                ({"rows": [{"item_id": "T07-control"}, *rows[1:]]}, "invalid label row"),
                ({"fixture_sha256": "0" * 64}, "bound to another protocol or fixture"),
            ):
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    load_labels(study.labels(**broken), fixture, digest)  # type: ignore[arg-type]


class AnalysisTests(unittest.TestCase):
    def test_the_protocol_objective_is_the_one_analyze_uses_unless_told_otherwise(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            inputs = study.inputs()
            # One false alarm is allowed. Spending it on the unsupported check catches three planted errors,
            # and spending it on the strengthened check catches two, which the protocol's objective counts double.
            raised = {"T01-control": ("unsupported_claim", 0.65), "T02-control": ("strengthened_claim", 0.65),
                      **{f"{topic}-unsupported": ("unsupported_claim", 0.6) for topic in DEVELOPMENT[:3]},
                      **{f"{topic}-strengthened": ("strengthened_claim", 0.6) for topic in DEVELOPMENT[:2]}}
            scores = json.loads(inputs["development"]["scores"].read_text(encoding="utf-8"))
            for row in scores["scores"]:
                check, probability = raised.get(row["item_id"], (None, 0.0))
                row["jev_probability"] = probability if row["check"] == check else 0.1
            inputs["development"]["scores"].write_text(json.dumps(scores), encoding="utf-8")
            chosen = {name: analyze(study.protocol, inputs, **options)["configurations"]["jev_alone_per_check"][
                "budgets"]["person"]["cutoffs"]["jev"] for name, options in (
                    ("default", {}), ("protocol", {"objective": tuning_objective}), ("pooled", {"objective": pooled}))}
        strictest = max(GRID)
        self.assertEqual(chosen["default"], {"unsupported_claim": strictest, "strengthened_claim": 0.6,
                                             "reversed_claim": strictest})
        self.assertEqual(chosen["default"], chosen["protocol"])
        self.assertEqual(chosen["pooled"], {"unsupported_claim": 0.6, "strengthened_claim": strictest,
                                            "reversed_claim": strictest})

    def test_cutoffs_tuned_on_development_dates_are_reported_on_later_dates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            analysis = analyze(study.protocol, study.inputs(), objective=pooled)
        # Development controls are untouched, not verified, and all six count against the budget.
        self.assertEqual(analysis["development"], {
            "fixture_sha256": analysis["development"]["fixture_sha256"], "days": ["2026-08-17", "2026-08-18"],
            "controls": 6, "controls_verified": False})
        self.assertEqual(analysis["budgets"]["repair"]["development_false_alarms_allowed"], 0)
        self.assertEqual(analysis["budgets"]["person"]["development_false_alarms_allowed"], 1)
        evaluation = analysis["evaluation"]
        self.assertEqual((evaluation["days"], evaluation["controls"], evaluation["clean_controls"]),
                         (["2026-12-01"], 6, 5))
        self.assertEqual(evaluation["labelled_problems"], {"unsupported": 0, "strengthened": 1, "reversed": 0})
        # The three seeded versions of the labelled-problem topic leave every rate.
        self.assertEqual(evaluation["seeded_items_on_labelled_problems"], 3)

        jev = analysis["configurations"]["jev_alone"]["budgets"]
        # The development control Jev scores 0.75 forces Jev alone above the strengthened items' 0.7.
        self.assertEqual(jev["repair"]["cutoffs"], _cutoffs(0.9, None))
        self.assertEqual(jev["repair"]["development"]["detected"]["strengthened"]["trials"], 6)
        self.assertEqual(jev["repair"]["development"]["unverified_controls_flagged"]["successes"], 0)
        self.assertNotIn("false_alarms", jev["repair"]["development"])
        self.assertEqual(jev["repair"]["evaluation"]["detected"]["strengthened"]["successes"], 0)
        self.assertEqual(jev["repair"]["evaluation"]["detected"]["strengthened"]["trials"], 5)
        self.assertEqual(jev["repair"]["evaluation"]["detected"]["unsupported"]["successes"], 5)
        # The control a person labeled strengthened is a real problem, and Jev at 0.9 acts on it.
        self.assertEqual(jev["repair"]["evaluation"]["labelled_problems_flagged"]["successes"], 1)
        self.assertEqual(jev["repair"]["evaluation"]["false_alarms"]["trials"], 5)
        self.assertIsNone(jev["repair"]["evaluation_paired_with_reference"])
        self.assertEqual(jev["person"]["cutoffs"], _cutoffs(0.7, None))
        self.assertEqual(jev["person"]["development"]["unverified_controls_flagged"]["successes"], 1)

        confirm = analysis["configurations"]["confirm_same_check"]["budgets"]["repair"]
        # Decider scores that control 0.1, so the pair can lower Jev's cutoff without a false alarm.
        self.assertEqual(confirm["cutoffs"], _cutoffs(0.7, 0.6))
        self.assertEqual(confirm["evaluation"]["false_alarms"]["successes"], 0)
        self.assertEqual(confirm["evaluation"]["detected"]["strengthened"]["successes"], 5)
        self.assertEqual(confirm["evaluation_paired_with_reference"]["strengthened"],
                         {"both": 0, "only_this": 5, "only_reference": 0, "neither": 0})

        production = analysis["production"]
        self.assertEqual(production["cutoffs"], _cutoffs(0.8, 0.8))
        self.assertEqual(production["evaluation"]["detected"]["strengthened"]["successes"], 0)
        self.assertEqual(production["evaluation"]["detected"]["reversed"]["successes"], 5)

        routing = analysis["configurations"]["jev_alone"]["evaluation_routing"]
        self.assertEqual(routing["strengthened"], {"repair": 0, "person": 5, "pass": 0})
        self.assertEqual(routing["unsupported"], {"repair": 5, "person": 0, "pass": 0})
        self.assertEqual(routing["clean_control"], {"repair": 0, "person": 0, "pass": 5})
        self.assertEqual(routing["labelled_problem"], {"repair": 1, "person": 0, "pass": 0})

        table = markdown_summary(analysis)
        self.assertIn("| production | not tuned | jev 0.80, decider 0.80 | 0/5; 0.0%", table)
        self.assertIn("| confirm_same_check | repair | jev 0.70, decider 0.60 |", table)
        self.assertIn("| jev_alone_per_check | repair | jev 0.90/0.70/0.90 |", table)

    def test_a_configuration_with_no_cutoffs_in_budget_is_reported_as_such(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            inputs = study.inputs()
            scores = json.loads(inputs["development"]["scores"].read_text(encoding="utf-8"))
            for row in scores["scores"]:
                if row["item_id"] == "T01-control":
                    row["jev_probability"] = 0.95
            inputs["development"]["scores"].write_text(json.dumps(scores), encoding="utf-8")
            analysis = analyze(study.protocol, inputs, objective=pooled)
        jev = analysis["configurations"]["jev_alone"]
        self.assertIsNone(jev["budgets"]["repair"])
        self.assertIsNone(jev["evaluation_routing"])
        self.assertIsNone(analysis["configurations"]["confirm_same_check"]["budgets"]["repair"][
            "evaluation_paired_with_reference"])
        self.assertIn("| jev_alone | repair | none within budget | not applicable |", markdown_summary(analysis))

    def test_analysis_refuses_dates_labels_and_scores_that_break_the_design(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory), evaluation_day="2026-08-18")
            with self.assertRaisesRegex(ValueError, "later than every development day"):
                analyze(study.protocol, study.inputs(), objective=pooled)
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            with self.assertRaisesRegex(ValueError, "evaluation labels must be frozen before that role's run"):
                analyze(study.protocol, study.inputs(frozen_at="2999-01-01T00:00:00+00:00"), objective=pooled)
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            inputs = study.inputs()
            partial = json.loads(inputs["evaluation"]["scores"].read_text(encoding="utf-8"))
            partial["status"] = "partial"
            inputs["evaluation"]["scores"].write_text(json.dumps(partial), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "complete measured run"):
                analyze(study.protocol, inputs, objective=pooled)
            swapped = {"development": inputs["development"],
                       "evaluation": {**inputs["evaluation"], "scores": inputs["development"]["scores"]}}
            with self.assertRaisesRegex(ValueError, "complete measured run of that role"):
                analyze(study.protocol, swapped, objective=pooled)
        with tempfile.TemporaryDirectory() as directory:
            study = Study(Path(directory))
            inputs = study.inputs()
            # Two controls trade labels: the shape, the coverage, and every count stay the same.
            labels = json.loads(inputs["evaluation"]["labels"].read_text(encoding="utf-8"))
            first, second = labels["labels"][0], next(
                row for row in labels["labels"] if row["support"] != labels["labels"][0]["support"])
            first["support"], second["support"] = second["support"], first["support"]
            inputs["evaluation"]["labels"].write_text(json.dumps(labels), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "evaluation labels differ from the protocol hash"):
                analyze(study.protocol, inputs, objective=pooled)
        for budgets in ({"repair": 0.3, "person": 0.1}, {"repair": 0.05}, {"repair": 0, "person": 0.1}):
            with self.subTest(budgets=budgets), tempfile.TemporaryDirectory() as directory:
                study = Study(Path(directory), budgets=budgets)  # type: ignore[arg-type]
                with self.assertRaisesRegex(ValueError, "false-alarm budgets"):
                    analyze(study.protocol, study.inputs(), objective=pooled)


class DraftProtocolTests(unittest.TestCase):
    PATH = PROTOCOLS / "jev-sensitivity-v2.json"

    def test_the_committed_draft_binds_the_development_fixture_and_cannot_run(self) -> None:
        protocol = load_protocol(self.PATH)
        self.assertEqual(protocol["fixtures"]["development"]["sha256"], hashlib.sha256(SEEDS.read_bytes()).hexdigest())
        budgets, grid = _plan(protocol)
        self.assertLessEqual(budgets["repair"], budgets["person"])
        self.assertIn(0.8, grid)
        self.assertEqual(set(protocol["analysis"]["rules"]), set(RULES))
        self.assertEqual(protocol["analysis"]["tuning_objective"]["weights"], OBJECTIVE_WEIGHTS)
        self.assertEqual(set(OBJECTIVE_WEIGHTS), set(SEEDED_KINDS))
        self.assertEqual(protocol["authorization"]["retry"], {
            "max_attempts": MAX_ATTEMPTS, "delays_seconds": list(RETRY_DELAYS_SECONDS),
            "http_status_codes": sorted(RETRY_STATUS_CODES)})
        self.assertEqual(len(RETRY_DELAYS_SECONDS), MAX_ATTEMPTS - 1)
        if protocol["authorization"]["authorized_at"] is None:
            with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
                    ValueError, "frozen, authorized protocol"):
                run(SEEDS, "development", "measured", Path(directory) / "out", protocol_path=self.PATH,
                    cost_ceiling_usd=1.0)

    def test_each_study_refuses_the_other_studys_protocol(self) -> None:
        with self.assertRaisesRegex(ValueError, "protocol schema_version must be 2"):
            load_protocol(PROTOCOLS / "jev-sensitivity-v1.json")
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
                ValueError, "protocol schema_version must be 1"):
            jev_sensitivity.run(SEEDS, "dry_run", Path(directory) / "out", protocol_path=self.PATH,
                                cost_ceiling_usd=1.0)


class PublishedAnalysisTests(unittest.TestCase):
    EVIDENCE = Path(__file__).parents[2] / "docs" / "results" / "jev-sensitivity-v2-evidence"
    PROTOCOL = PROTOCOLS / "jev-sensitivity-v2.json"

    def test_bundle_matches_its_checksums_and_the_frozen_protocol(self) -> None:
        for line in (self.EVIDENCE / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            digest, name = line.split("  ")
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256((self.EVIDENCE / name).read_bytes()).hexdigest(), digest)
        analysis = json.loads((self.EVIDENCE / "analysis.json").read_text(encoding="utf-8"))
        protocol = load_protocol(self.PROTOCOL)
        self.assertEqual(analysis["protocol_sha256"], hashlib.sha256(self.PROTOCOL.read_bytes()).hexdigest())
        self.assertEqual(protocol["status"], "frozen_for_run")
        for role in ("development", "evaluation"):
            self.assertEqual(analysis[role]["fixture_sha256"], protocol["fixtures"][role]["sha256"])
        # The committed labels are the ones the analysis counted.
        labels = json.loads((SEEDS.parent / "jev-sensitivity-v2-evaluation-labels.json").read_text(encoding="utf-8"))
        self.assertEqual(labels["fixture_sha256"], analysis["evaluation"]["fixture_sha256"])
        clean = sum(row["support"] == "supported" for row in labels["labels"])
        self.assertEqual((len(labels["labels"]), clean),
                         (analysis["evaluation"]["controls"], analysis["evaluation"]["clean_controls"]))
        self.assertEqual(set(analysis["configurations"]), set(CONFIGURATIONS))

    def test_committed_summary_regenerates_from_the_committed_analysis(self) -> None:
        analysis = json.loads((self.EVIDENCE / "analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(markdown_summary(analysis), (self.EVIDENCE / "summary.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
