import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_runner.budget import GenerationBudget
from agent_runner.failures import FailureRecord
from agent_runner.models import ProviderError
from agent_runner.runner import RunnerSettings
from publication_failures import MODEL_LABELS, parse_generation_failures, summarize_failed_chain
from run_daily_briefing import PRODUCTION_MODEL_CHAIN, run_fallback_chain


def failed_log(chain, attempts):
    return {"schema_version": 2, "status": "failed", "model_chain": chain, "attempts": [
        {"model": model, "status": "failed", "failure": FailureRecord("empty_response").payload()}
        for model in attempts
    ]}


class PublicationFailureTests(unittest.TestCase):
    def test_structured_codes_ignore_private_error_wording(self):
        reasons = [
            FailureRecord("validation_failed", checks=("repeated_topic",)),
            FailureRecord("empty_response"),
            FailureRecord("invalid_request", status_code=400),
        ]
        models = list(MODEL_LABELS)[:len(reasons)]
        log = {"schema_version": 2, "status": "failed", "model_chain": models, "attempts": [
            {"model": model, "status": "failed", "failure": reason.payload(),
             "failure_reason": "private arbitrary message"}
            for model, reason in zip(models, reasons, strict=True)
        ]}
        failures = summarize_failed_chain(log)
        self.assertEqual([failure.reason for failure in failures],
                         ["duplicate_story", "empty_response", "invalid_request"])
        self.assertNotIn("private", str(failures))
        self.assertEqual(parse_generation_failures([f.payload() for f in failures]), failures)

    def test_prefix_of_the_chain_projects_the_models_that_ran(self):
        chain = [candidate.model for candidate in PRODUCTION_MODEL_CHAIN]
        failures = summarize_failed_chain(failed_log(chain, chain[:2]))
        self.assertEqual([(f.model, f.reason) for f in failures],
                         [(chain[0], "empty_response"), (chain[1], "empty_response")])

    def test_misaligned_empty_or_overlong_attempts_project_nothing(self):
        chain = [candidate.model for candidate in PRODUCTION_MODEL_CHAIN]
        for attempts in [[chain[1]], [chain[0], chain[2]], [], chain + [chain[0]]]:
            with self.subTest(attempts=attempts):
                self.assertEqual(summarize_failed_chain(failed_log(chain, attempts)), ())

    def test_allowance_stop_keeps_the_failure_list(self):
        """Calls that fail without a reported cost exhaust the shared allowance before the chain ends."""
        seen = []

        def fake_run(provider, settings, run_dir, *, budget):
            seen.append(provider.model)
            run_dir.mkdir(parents=True)
            budget.reserve("x" * 120_000, {}, provider.max_tokens, 60)
            budget.settle(None)
            raise ProviderError("openrouter HTTP 503", transient=False, status_code=503)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = RunnerSettings(config_path=root / "c", prompt_path=root / "p", output_path=root / "o.md",
                                      corpus_path=root / "corpus.json")
            with (patch("run_daily_briefing.run_workflow", side_effect=fake_run),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                run_fallback_chain(settings, root / "run", max_tokens=100_000, budget=GenerationBudget())
            log = json.loads((root / "run/fallback-log.json").read_text(encoding="utf-8"))
        self.assertEqual(log["generation_budget"]["stop_reason"], "spending_allowance")
        self.assertLess(len(seen), len(PRODUCTION_MODEL_CHAIN))
        failures = summarize_failed_chain(log)
        self.assertEqual([failure.model for failure in failures], seen)

    def test_malformed_chain_projects_nothing(self):
        for log in [None, {"status": "ready"}, {"status": "failed", "model_chain": [[]]},
                    {"status": "failed", "model_chain": list(MODEL_LABELS), "attempts": []}]:
            with self.subTest(log=log):
                self.assertEqual(summarize_failed_chain(log), ())

    def test_history_rejects_untrusted_public_failure_text(self):
        for raw in [None, [{}], [{"model": "<script>", "reason": "generation_failed"}],
                    [{"model": "tencent/hy3", "reason": "secret"}],
                    [{"model": "tencent/hy3", "reason": "generation_failed", "raw": "secret"}]]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_generation_failures(raw)
