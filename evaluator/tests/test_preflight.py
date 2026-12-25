"""The credential-free preflight rehearses a planned run without a provider call."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import evaluator.__main__ as evaluator_cli
from agent_runner.hashing import sha256_file
from evaluator.preflight import preflight_run
from evaluator.runner import DEFAULT_SUITE, ROOT
from evaluator.tests.support import _final_provenance, _resume_fixture

PARITY_V4 = ROOT / "evaluator" / "protocols" / "parity-v4.json"
PROTOCOL_ARGS: dict[str, Any] = dict(
    providers=[("openrouter", "deepseek/deepseek-v4-flash"), ("openrouter", "tencent/hy3")],
    prompt_versions={
        "production-runner": ROOT / "briefing-runner-prompt.md",
        "runner-deepseek-v4-flash": ROOT / "evaluator/prompts/briefing-runner-prompt-deepseek-v4-flash.md",
    },
    trials=5, timeout=300, temperature=0.0, reasoning="disabled", reasoning_effort=None,
    suite_path=DEFAULT_SUITE,
    corpus_path=ROOT / "evaluator/fixtures/generation-corpus.json",
    resume=False, run_kind="final", execution_seed=20260901,
    source_tag="preflight-rehearsal-source", cost_ceiling_usd=5.0, cost_ceiling_provider="openrouter",
)
# 2 models x 2 prompts x 5 trials x (40 authored cases + 10 clean twins).
CURRENT_SUITE_ROWS = 1000


def _current_protocol(directory: Path) -> Path:
    """Write a copy of the frozen Parity v4 protocol rebound to the current suite.

    The planner reads only the current suite version, so a frozen protocol for an
    older suite cannot be rehearsed at this revision. The copy keeps every other
    pinned input, control, and authorization field.
    """
    protocol = json.loads(PARITY_V4.read_text(encoding="utf-8"))
    suite = json.loads(DEFAULT_SUITE.read_text(encoding="utf-8"))
    protocol["protocol_id"] = "preflight-rehearsal"
    protocol["suite"] = {
        "path": DEFAULT_SUITE.relative_to(ROOT).as_posix(),
        "sha256": sha256_file(DEFAULT_SUITE),
        "version": suite["schema_version"],
    }
    protocol["controls"]["planned_rows"] = CURRENT_SUITE_ROWS
    path = directory / "protocol.json"
    path.write_text(json.dumps(protocol), encoding="utf-8")
    return path


def _failed(result: dict[str, Any]) -> dict[str, bool]:
    return {check["name"]: check["fatal"] for check in result["checks"] if not check["ok"]}


class FrozenProtocolPreflightTest(unittest.TestCase):
    @patch.dict(os.environ, {"OPENROUTER_API_KEY": ""})
    def test_plan_command_binds_protocol_without_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = preflight_run(
                **PROTOCOL_ARGS, protocol_path=_current_protocol(Path(temporary)),
                output_dir=Path(temporary) / "final", before_tag=True,
            )
        self.assertEqual(result["provider_calls"], 0)
        self.assertEqual(result["credentials"],
                         [{"provider": "openrouter", "requirement": "OPENROUTER_API_KEY", "present": False}])
        names = {check["name"] for check in result["checks"]}
        self.assertTrue({"protocol_hash", "protocol_suite", "protocol_prompts", "protocol_models",
                         "protocol_control:trials_per_case", "protocol_cost_ceiling", "plan",
                         "protocol_planned_rows", "output_dir"} <= names)
        hash_checks = [c for c in result["checks"] if c["name"] == "protocol_hash"]
        self.assertEqual(len(hash_checks), 9)
        self.assertTrue(all(c["ok"] for c in hash_checks))
        # Before the freeze and authorization only those protocol fields may fail; the
        # untagged source is deferred, never fatal, under before_tag.
        failed = _failed(result)
        self.assertLessEqual(set(failed), {"protocol_status", "protocol_authorized", "source"})
        self.assertFalse(failed.get("source", False))
        self.assertEqual(result["plan"]["planned_case_trials"], CURRENT_SUITE_ROWS)
        self.assertEqual(result["plan"]["execution_seed"], 20260901)
        self.assertEqual(result["plan"]["execution_order"], "prompt_interleaved_randomized")

    @patch("evaluator.preflight.final_source_provenance", side_effect=ValueError("untagged source"))
    def test_untagged_final_source_is_fatal_without_before_tag(self, _provenance: Any) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = preflight_run(**PROTOCOL_ARGS, protocol_path=_current_protocol(Path(temporary)),
                                   output_dir=Path(temporary) / "out", before_tag=False)
        self.assertFalse(result["ok"])
        self.assertTrue(_failed(result)["source"])

    def test_unreadable_protocol_is_a_failed_check(self) -> None:
        original = Path.read_text

        def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
            if path == protocol:
                raise PermissionError("protocol denied")
            return original(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as temporary:
            protocol = _current_protocol(Path(temporary))
            with patch.object(Path, "read_text", read_text), \
                    patch("evaluator.preflight.resolve_evaluation_plan") as resolve:
                result = preflight_run(**PROTOCOL_ARGS, protocol_path=protocol,
                                       output_dir=Path(temporary) / "out", before_tag=True)
        resolve.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(_failed(result)["protocol_parse"])
        self.assertEqual(result["provider_calls"], 0)
        self.assertIsNone(result["plan"])

    def test_control_drift_from_the_protocol_is_reported(self) -> None:
        drifted = {**PROTOCOL_ARGS, "trials": 3, "temperature": 0.2, "cost_ceiling_usd": 6.0,
                   "providers": [("openrouter", "deepseek/deepseek-v4-flash")]}
        with tempfile.TemporaryDirectory() as temporary:
            result = preflight_run(**drifted, protocol_path=_current_protocol(Path(temporary)),
                                   output_dir=Path(temporary) / "out", before_tag=True)
        failed = _failed(result)
        for name in ("protocol_control:trials_per_case", "protocol_control:temperature",
                     "protocol_cost_ceiling", "protocol_models", "protocol_planned_rows"):
            self.assertTrue(failed.get(name), name)

    def test_unpinned_corpus_and_reasoning_effort_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            protocol = _current_protocol(Path(temporary))
            pinned = json.loads(protocol.read_text(encoding="utf-8"))
            pinned["controls"]["reasoning_effort"] = "low"
            pinned["controls"]["reasoning"] = "enabled"
            protocol.write_text(json.dumps(pinned), encoding="utf-8")
            other = Path(temporary) / "other-corpus.json"
            other.write_bytes(PROTOCOL_ARGS["corpus_path"].read_bytes() + b"\n")
            matching = {**PROTOCOL_ARGS, "reasoning": "enabled", "reasoning_effort": "low"}
            for changes, expected in (
                ({}, set()),
                ({"reasoning": None}, set()),
                ({"reasoning_effort": "high"}, {"protocol_control:reasoning_effort"}),
                ({"corpus_path": other}, {"protocol_corpus"}),
                # Codex ignores the option and always uses medium effort.
                ({"providers": [("codex-cli", "fixture")]}, {"protocol_control:reasoning_effort"}),
            ):
                with self.subTest(expected=expected):
                    result = preflight_run(
                        **{**matching, **changes}, protocol_path=protocol,
                        output_dir=Path(temporary) / "out", before_tag=True)
                    failed = {name for name in _failed(result) if name in {
                        "protocol_control:reasoning", "protocol_control:reasoning_effort", "protocol_corpus"}}
                    self.assertEqual(failed, expected)

    def test_a_claude_run_matches_a_protocol_without_reasoning_controls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            protocol = _current_protocol(Path(temporary))
            pinned = json.loads(protocol.read_text(encoding="utf-8"))
            pinned["controls"].update(reasoning=None, reasoning_effort=None)
            protocol.write_text(json.dumps(pinned), encoding="utf-8")
            arguments = {**PROTOCOL_ARGS, "providers": [("claude-code-cli", "fixture")],
                         "reasoning": None, "reasoning_effort": "low"}
            result = preflight_run(**arguments, protocol_path=protocol,
                                   output_dir=Path(temporary) / "out", before_tag=True)
        names = {check["name"] for check in result["checks"] if check["ok"]}
        self.assertLessEqual({"protocol_control:reasoning", "protocol_control:reasoning_effort"}, names)

    def test_malformed_protocol_inputs_are_a_failed_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            protocol = _current_protocol(Path(temporary))
            pinned = json.loads(protocol.read_text(encoding="utf-8"))
            entry = {"path": pinned["inputs"][0]["path"], "sha256": ["x"]}
            for inputs, expected in ((None, "protocol_inputs"), ("text", "protocol_inputs"),
                                     ({}, "protocol_inputs"), ([entry], "protocol_corpus")):
                with self.subTest(inputs=inputs):
                    protocol.write_text(json.dumps({**pinned, "inputs": inputs}), encoding="utf-8")
                    result = preflight_run(**PROTOCOL_ARGS, protocol_path=protocol,
                                           output_dir=Path(temporary) / "out", before_tag=True)
                    self.assertTrue(_failed(result)[expected])

    def test_hash_drift_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            protocol = json.loads(_current_protocol(Path(temporary)).read_text(encoding="utf-8"))
            protocol["inputs"][0]["sha256"] = "0" * 64
            drifted = Path(temporary) / "protocol.json"
            drifted.write_text(json.dumps(protocol), encoding="utf-8")
            result = preflight_run(**{**PROTOCOL_ARGS, "protocol_path": drifted},
                                   output_dir=Path(temporary) / "out", before_tag=True)
        self.assertTrue(_failed(result)["protocol_hash"])
        detail = [c["detail"] for c in result["checks"] if c["name"] == "protocol_hash" and not c["ok"]]
        self.assertEqual(detail, ["evaluator/fixtures/generation-corpus.json differs from the protocol hash"])


class OutputDirectoryPreflightTest(unittest.TestCase):
    def _development(self, temporary: Path, **overrides: Any) -> dict[str, Any]:
        suite, prompt, results = _resume_fixture(temporary)
        protocol = temporary / "protocol.json"
        protocol.write_text(json.dumps({"protocol_id": "fixture"}), encoding="utf-8")
        arguments: dict[str, Any] = dict(
            providers=[("openrouter", "fixture/model")],
            prompt_versions={"fixture": prompt},
            trials=1, timeout=30, temperature=None, reasoning=None, reasoning_effort=None,
            suite_path=suite, corpus_path=ROOT / "evaluator/fixtures/generation-corpus.json",
            protocol_path=protocol, output_dir=results, resume=False, run_kind="development",
            execution_seed=None, source_tag=None, cost_ceiling_usd=None, cost_ceiling_provider=None,
        )
        arguments.update(overrides)
        return preflight_run(**arguments)

    def test_development_run_passes_and_existing_directory_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = self._development(Path(temporary))
            self.assertTrue(result["ok"], _failed(result))
            self.assertEqual(result["plan"]["planned_case_trials"], 3)
            (Path(temporary) / "results").mkdir()
            result = self._development(Path(temporary))
            self.assertTrue(_failed(result)["output_dir"])

    def test_resumed_final_run_is_checked_against_its_recorded_seed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            prompt = Path(temporary) / "prompt.md"
            final: dict[str, Any] = dict(run_kind="final", source_tag="portfolio-v2-source",
                                         prompt_versions={"first": prompt, "second": prompt})
            with patch("evaluator.preflight.final_source_provenance", return_value=_final_provenance()):
                first = self._development(Path(temporary), execution_seed=7, **final)
                self.assertEqual(first["plan"]["execution_seed"], 7)
                results.mkdir()
                with patch("evaluator.preflight.validate_resume") as validate:
                    (results / "manifest.json").write_text(json.dumps(
                        {"run_status": "running", "completed_at": None, "execution_seed": 7}), encoding="utf-8")
                    resumed = self._development(Path(temporary), resume=True, **final)
        self.assertEqual(resumed["plan"]["execution_seed"], 7)
        self.assertEqual(validate.call_args.args[1].execution_seed, 7)
        self.assertNotIn("output_dir", _failed(resumed))

    def test_resume_requires_a_running_compatible_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            results = Path(temporary) / "results"
            results.mkdir()
            (results / "manifest.json").write_text(json.dumps({"run_status": "complete"}), encoding="utf-8")
            result = self._development(Path(temporary), resume=True)
            self.assertTrue(_failed(result)["output_dir"])
            (results / "manifest.json").write_text(
                json.dumps({"run_status": "running", "completed_at": None, "trials_per_case": 9}), encoding="utf-8"
            )
            result = self._development(Path(temporary), resume=True)
            self.assertIn("immutable fields differ", [c["detail"] for c in result["checks"]
                                                      if c["name"] == "output_dir"][0])

    def test_resume_checks_the_saved_rows_as_the_run_does(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / "results" / "manifest.json"
            manifest.parent.mkdir()
            running: dict[str, Any] = {"run_status": "running", "completed_at": None}
            manifest.write_text(json.dumps(running), encoding="utf-8")
            with patch("evaluator.preflight.validate_resume") as validate:
                self._development(Path(temporary), resume=True)
            running = {**validate.call_args.args[1].identity, **running, "observed_ceiling_cost_usd": 0.0}
            for results, problem in (([], None), ([{"case_id": "other"}], "not an exact execution-plan prefix")):
                with self.subTest(problem=problem):
                    manifest.write_text(json.dumps({**running, "results": results}), encoding="utf-8")
                    result = self._development(Path(temporary), resume=True)
                    check = next(c for c in result["checks"] if c["name"] == "output_dir")
                    self.assertEqual(check["ok"], problem is None, check["detail"])
                    self.assertIn(problem or "", check["detail"])


class PreflightCliTest(unittest.TestCase):
    def test_cli_exit_code_follows_the_verdict_and_makes_no_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            suite, prompt, results = _resume_fixture(Path(temporary))
            protocol = Path(temporary) / "protocol.json"
            protocol.write_text(json.dumps({"protocol_id": "fixture"}), encoding="utf-8")
            argv = ["evaluator", "preflight", "--provider", "openrouter=fixture/model",
                    "--prompt", f"fixture={prompt}", "--suite", str(suite), "--protocol", str(protocol),
                    "--output-dir", str(results)]
            stdout = io.StringIO()
            with redirect_stdout(stdout), patch.object(sys, "argv", argv), \
                    patch("evaluator.adapters.ProductionParityAdapter.generate_structured",
                          side_effect=AssertionError("preflight must not call a provider")):
                self.assertEqual(evaluator_cli.main(), 0)
            self.assertTrue(json.loads(stdout.getvalue())["ok"])
            results.mkdir()
            with redirect_stdout(io.StringIO()), patch.object(sys, "argv", argv):
                self.assertEqual(evaluator_cli.main(), 1)

    def test_preflight_shares_the_run_options(self) -> None:
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr), self.assertRaises(SystemExit) as raised:
            with patch.object(sys, "argv", ["evaluator", "run", "--before-tag"]):
                evaluator_cli.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("unrecognized arguments: --before-tag", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
